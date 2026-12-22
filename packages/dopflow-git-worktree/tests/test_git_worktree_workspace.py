"""Unit tests for `GitWorktreeProvider`."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from dopflow_git_worktree.workspace import (
    GitResult,
    GitWorktreeProvider,
    KeepError,
    default_git_command,
)

PREPARE = (
    "echo committed > committed.txt && git add committed.txt && "
    "git -c user.email=t@example.com -c user.name=t commit -q -m lane && "
    "echo modified >> base.txt && rm gone.txt && mkdir -p new && echo fresh > new/untracked.txt"
)
SCRIBBLE = "echo scribbled >> base.txt && echo scribbled > committed.txt && echo x > stray.txt && rm new/untracked.txt"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.rstrip("\r\n")


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path


def _workspace_diff(cwd: Path, ref: str) -> list[str]:
    """Files differing between `ref` and the whole working tree (tracked and untracked)."""
    cmd = (
        '(export GIT_INDEX_FILE="$(mktemp -u)"; git read-tree HEAD && git add -A && '
        f'git diff --cached --name-only {ref}; rm -f "$GIT_INDEX_FILE")'
    )
    return subprocess.run(["sh", "-c", cmd], cwd=cwd, check=True, capture_output=True, text=True).stdout.split()


def _change(path: Path, base: str) -> tuple[str, str, dict[str, str]]:
    untracked = _git(path, "ls-files", "--others", "--exclude-standard").split()
    return (
        _git(path, "diff", base),
        _git(path, "status", "--porcelain"),
        {name: (path / name).read_text(encoding="utf-8") for name in untracked},
    )


def _state(path: Path) -> dict[str, str]:
    return {
        str(p.relative_to(path)): p.read_text(encoding="utf-8")
        for p in sorted(path.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(path).parts
    }


def test_git_worktree_create_only_keeping_and_reset(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_sha = _git(repo, "rev-parse", "HEAD")

    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-1", "HEAD")
    assert ws.path.is_dir()
    assert _git(repo, "status", "--porcelain") == ""  # .dopflow/ is excluded

    (ws.path / "committed.txt").write_text("v1\n", encoding="utf-8")
    _git(ws.path, "add", "committed.txt")
    _git(ws.path, "commit", "-m", "work")
    (ws.path / "committed.txt").write_text("v2 dirty\n", encoding="utf-8")
    (ws.path / "untracked.txt").write_text("scratch\n", encoding="utf-8")

    kept = provider.reset(ws, base_sha, "run1-lane1-TASK-1")
    assert "refs/dop/kept/run1-lane1-TASK-1" in kept
    assert "refs/dop/kept/run1-lane1-TASK-1-wip" in kept
    assert _git(ws.path, "rev-parse", "HEAD") == base_sha
    assert _git(ws.path, "status", "--porcelain") == ""
    assert _git(repo, "stash", "list") == ""

    (ws.path / "other.txt").write_text("second wip\n", encoding="utf-8")
    kept2 = provider.keep(ws, "run1-lane1-TASK-1")
    assert "refs/dop/kept/run1-lane1-TASK-1-wip-2" in kept2


def test_git_worktree_preserves_and_lists_existing_legacy_refs(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-legacy", "HEAD")

    (ws.path / "legacy.txt").write_text("saved earlier\n", encoding="utf-8")
    legacy_commit, _ = provider._state_commit(ws, "legacy wip")
    legacy_ref = "refs/dop/parked/old-run-wip"
    _git(repo, "update-ref", legacy_ref, legacy_commit)
    legacy_head_ref = "refs/dop/parked/old-run"
    head_sha = _git(ws.path, "rev-parse", "HEAD")
    _git(repo, "update-ref", legacy_head_ref, head_sha)

    reused = provider.keep(ws, "new-run")
    assert reused == [legacy_ref]

    (ws.path / "fresh.txt").write_text("new work\n", encoding="utf-8")
    new_kept = provider.keep(ws, "new-run")
    assert new_kept == ["refs/dop/kept/new-run-wip"]
    assert _git(repo, "rev-parse", legacy_ref) == legacy_commit
    assert _git(repo, "rev-parse", legacy_head_ref) == head_sha

    all_kept = provider.kept_refs()
    assert legacy_ref in all_kept
    assert legacy_head_ref in all_kept
    assert "refs/dop/kept/new-run-wip" in all_kept


def test_git_worktree_never_resets_when_keeping_fails(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_sha = _git(repo, "rev-parse", "HEAD")
    seen_commands: list[list[str]] = []

    def failing_update_ref(
        args: Sequence[str], cwd: Path, env: dict[str, str] | None
    ) -> GitResult:
        seen_commands.append(list(args))
        if args and args[0] == "update-ref":
            return GitResult(1, "", "simulated update-ref failure")
        return default_git_command(args, cwd, env)

    provider = GitWorktreeProvider(repo, git=failing_update_ref)
    ws = provider.acquire("lane-safe", "HEAD")
    (ws.path / "precious.txt").write_text("do not lose me\n", encoding="utf-8")

    with pytest.raises(KeepError):
        provider.reset(ws, base_sha, "run-fail")

    assert not any(cmd[:2] == ["reset", "--hard"] for cmd in seen_commands)
    assert not any(cmd[:1] == ["clean"] for cmd in seen_commands)
    assert (ws.path / "precious.txt").read_text(encoding="utf-8") == "do not lose me\n"


def test_the_copy_shows_the_lane_change_and_keeps_its_writes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "gone.txt").write_text("gone\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "files")

    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-1", "main")
    subprocess.run(["/bin/sh", "-c", PREPARE], cwd=ws.path, check=True)
    lane_change = _change(ws.path, "main")
    lane_files = _state(ws.path)

    copy = provider.checkout_copy(ws, "run/T-1/review-1")
    assert copy.path != ws.path
    assert copy.base_ref == ws.base_ref and copy.lane == ws.lane
    assert _change(copy.path, "main") == lane_change
    assert "new/" in lane_change[1] and " D gone.txt" in lane_change[1]

    subprocess.run(["/bin/sh", "-c", SCRIBBLE], cwd=copy.path, check=True)
    _git(copy.path, "add", "-A")
    _git(copy.path, "commit", "-q", "-m", "scribble")
    assert _state(ws.path) == lane_files
    assert _change(ws.path, "main") == lane_change

    provider.remove_copy(copy)
    assert not copy.path.exists()
    assert str(copy.path) not in _git(repo, "worktree", "list", "--porcelain")
    assert _state(ws.path) == lane_files


def test_git_snapshot_ref_holds_uncommitted_state(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-T", "HEAD")
    (ws.path / "README.md").write_text("changed in round 1\n", encoding="utf-8")
    (ws.path / "new.txt").write_text("untracked in round 1\n", encoding="utf-8")
    ref = provider.snapshot(ws, "run1/T/review-1")
    assert ref is not None and ref.startswith("refs/dop/snapshots/")
    assert _workspace_diff(ws.path, ref) == []
    (ws.path / "later.py").write_text("x\n", encoding="utf-8")
    _git(ws.path, "add", "later.py")
    (ws.path / "new.txt").write_text("changed in round 2\n", encoding="utf-8")
    (ws.path / "fresh.txt").write_text("untracked in round 2\n", encoding="utf-8")
    assert _workspace_diff(ws.path, ref) == ["fresh.txt", "later.py", "new.txt"]
    assert provider.snapshot(ws, "run1/T/review-1") != ref
    status = _git(ws.path, "status", "--porcelain").splitlines()
    assert sorted(status) == [" M README.md", "?? fresh.txt", "?? new.txt", "A  later.py"]


def _lane_after_main_moved(repo: Path, rebase: bool) -> tuple[GitWorktreeProvider, object]:
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-1", "main")
    (ws.path / "lane.py").write_text("x\n", encoding="utf-8")
    _git(ws.path, "add", "-A")
    _git(ws.path, "commit", "-q", "-m", "lane")
    (repo / "tests").mkdir()
    (repo / "tests" / "t.py").write_text("y\n" * 100, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main moves")
    if rebase:
        _git(ws.path, "rebase", "-q", "main")
    return provider, ws


def test_diff_stats_ignore_commits_the_base_gained_with_or_without_rebase(tmp_path: Path) -> None:
    for name, rebase in (("rebased", True), ("unrebased", False)):
        repo = _init_repo(tmp_path / name)
        provider, ws = _lane_after_main_moved(repo, rebase=rebase)
        assert provider.diff_stats(ws) == [("lane.py", 1, 0)]  # type: ignore[arg-type]

    repo = _init_repo(tmp_path / "reused")
    provider, _ = _lane_after_main_moved(repo, rebase=False)
    again = provider.acquire("lane-1", "main")
    assert provider.diff_stats(again) == [("lane.py", 1, 0)]


def test_release_keeps_dirty_or_unmerged_lanes_and_removes_clean_merged_lanes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-r", "main")
    (ws.path / "work.txt").write_text("done\n", encoding="utf-8")
    _git(ws.path, "add", "work.txt")
    _git(ws.path, "commit", "-q", "-m", "lane work")

    # unmerged: kept
    res = provider.release(ws)
    assert not res.released and "main does not contain the lane's HEAD" in res.reason

    # merge onto main, then dirty: kept
    _git(repo, "merge", "-q", "--ff-only", ws.branch or "")
    (ws.path / "stray.txt").write_text("dirty\n", encoding="utf-8")
    res = provider.release(ws)
    assert not res.released and "uncommitted changes" in res.reason

    # clean and merged: released
    (ws.path / "stray.txt").unlink()
    res = provider.release(ws)
    assert res.released
    assert not ws.path.exists()
    assert not _git(repo, "branch", "--list", ws.branch or "")


def test_release_deletes_branch_where_base_is_checked_out(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "branch", "release-base")
    base_checkout = tmp_path / "base-checkout"
    _git(repo, "worktree", "add", "-q", str(base_checkout), "release-base")
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-rb", "release-base")
    (ws.path / "x.txt").write_text("x\n", encoding="utf-8")
    _git(ws.path, "add", "x.txt")
    _git(ws.path, "commit", "-q", "-m", "work")
    _git(base_checkout, "merge", "-q", "--ff-only", ws.branch or "")

    res = provider.release(ws)
    assert res.released and "kept branch" not in res.reason
    assert not ws.path.exists()
    assert not _git(repo, "branch", "--list", ws.branch or "")


def test_git_worktree_sets_git_ceiling_directories_on_workspace_env(tmp_path: Path) -> None:
    import os

    repo = _init_repo(tmp_path / "repo")
    (repo / "sub").mkdir()
    (repo / "sub" / "f.txt").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "sub/f.txt")
    _git(repo, "commit", "-q", "-m", "add sub")

    provider = GitWorktreeProvider(repo)
    lane_ws = provider.acquire("lane-ceil", "main")
    reused_ws = provider.acquire("lane-ceil", "main")
    branch_ws = provider.acquire_branch("wave-int", "main")
    copy_ws = provider.checkout_copy(lane_ws, "copy-ceil")
    try:
        stray = repo / ".dopflow" / "runs" / "r1" / "tmp"
        stray.mkdir(parents=True)

        for ws in (lane_ws, reused_ws, branch_ws, copy_ws):
            assert "GIT_CEILING_DIRECTORIES" in ws.env
            env = {**os.environ, **ws.env}

            # Inside the workspace (and its subdirectories), git still resolves the worktree
            for inside in (ws.path, ws.path / "sub"):
                res = subprocess.run(
                    ["git", "rev-parse", "--show-toplevel"],
                    cwd=inside,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                assert res.returncode == 0
                assert Path(res.stdout.strip()).resolve() == ws.path.resolve()

            # Inside a non-git directory under .dopflow/, git cannot walk up to repo/.git
            escaped = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=stray,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert escaped.returncode != 0

            # Inside the base checkout's own subdirectories, git still resolves the base repo
            base_sub = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=repo / "sub",
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert base_sub.returncode == 0
            assert Path(base_sub.stdout.strip()).resolve() == repo.resolve()
    finally:
        provider.remove_copy(copy_ws)


def test_git_worktree_contains_checks_commit_reachability(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_sha = _git(repo, "rev-parse", "HEAD")
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-contains", "HEAD")

    (ws.path / "work.txt").write_text("v1\n", encoding="utf-8")
    _git(ws.path, "add", "work.txt")
    _git(ws.path, "commit", "-m", "first work")
    work_sha = _git(ws.path, "rev-parse", "HEAD")

    assert provider.contains(ws, work_sha) is True
    assert provider.contains(ws, base_sha) is True

    # A second commit on top keeps work_sha reachable
    (ws.path / "work.txt").write_text("v2\n", encoding="utf-8")
    _git(ws.path, "add", "work.txt")
    _git(ws.path, "commit", "-m", "second work")
    assert provider.contains(ws, work_sha) is True

    # Resetting back to base makes work_sha unreachable from HEAD
    provider.reset(ws, base_sha, "discard-test")
    assert provider.contains(ws, work_sha) is False
    assert provider.contains(ws, "0" * 40) is False


def test_git_worktree_dirty_reports_uncommitted_changes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-dirty", "HEAD")

    assert provider.dirty(ws) is False

    # Untracked file makes the worktree dirty
    untracked = ws.path / "untracked.txt"
    untracked.write_text("hi\n", encoding="utf-8")
    assert provider.dirty(ws) is True

    # Staged file is also dirty
    _git(ws.path, "add", "untracked.txt")
    assert provider.dirty(ws) is True

    # Committing cleans it again
    _git(ws.path, "commit", "-q", "-m", "add untracked")
    assert provider.dirty(ws) is False

    # Modified tracked file is dirty
    untracked.write_text("changed\n", encoding="utf-8")
    assert provider.dirty(ws) is True


def test_git_worktree_excludes_only_runtime_dirs_and_replaces_legacy_exclude(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.write_text("# legacy\n.dopflow/\n", encoding="utf-8")

    provider = GitWorktreeProvider(repo)
    provider.acquire("lane-cfg", "HEAD")

    lines = exclude.read_text(encoding="utf-8").splitlines()
    assert ".dopflow/" not in lines
    assert ".dopflow/runs/" in lines and ".dopflow/worktrees/" in lines

    # Runtime dirs stay ignored while config files in .dopflow/ remain visible to git
    (repo / ".dopflow" / "runs" / "r1").mkdir(parents=True, exist_ok=True)
    (repo / ".dopflow" / "runs" / "r1" / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (repo / ".dopflow" / "workflow.yaml").write_text("version: 1\n", encoding="utf-8")
    status = _git(repo, "status", "--porcelain", "-uall")
    assert ".dopflow/workflow.yaml" in status
    assert ".dopflow/runs" not in status
    assert ".dopflow/worktrees" not in status




def test_main_checkout_is_the_repo_itself_in_the_main_checkout(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    assert GitWorktreeProvider.from_repo(repo).main_checkout() == repo.resolve()


def test_main_checkout_of_a_linked_worktree_is_the_main_checkout(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(linked))
    assert GitWorktreeProvider.from_repo(linked).main_checkout() == repo.resolve()


def test_main_checkout_names_none_when_git_cannot_tell(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert GitWorktreeProvider.from_repo(plain).main_checkout() is None


def test_from_repo_takes_the_worktrees_root(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    root = tmp_path / "lanes"
    provider = GitWorktreeProvider.from_repo(repo, worktrees_root=root)
    assert provider.lane_path("a") == root.resolve() / "a"
    assert GitWorktreeProvider.from_repo(repo).worktrees_root == repo.resolve() / ".dopflow" / "worktrees"
