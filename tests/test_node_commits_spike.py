"""Spike prototypes and ADR checks for per-node commits and merge-based landing (ADR-0008)."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

from dopflow.audit import _parse_trailer
from dopflow_git_worktree.workspace import GitWorktreeProvider

ROOT = Path(__file__).resolve().parent.parent
ADR_PATH = ROOT / "docs" / "adr" / "0008-node-commits-and-merge-landing.md"
SPIKE_PATH = ROOT / "docs" / "spikes" / "node-commits-and-merge-landing.md"

# Field 3 of a node-commit `Dopflow:` trailer: `<flow>/<step>#<attempt>`
NODE_ATTEMPT_RE = re.compile(r"^([A-Za-z0-9_-]+/[A-Za-z0-9_-]+)#([1-9][0-9]*)$")

# One-sentence-per-line check matching tests/test_docs.py
_SECOND_SENTENCE = re.compile(r"[.!?] +[A-Z`]")
_LIST_NUMBER = re.compile(r"^\s*\d+\. ")
_CODE_SPAN = re.compile(r"`[^`]*`")
_LINK_TARGET = re.compile(r"\]\([^)]*\)")


def _git(repo: Path, *args: str, stdin: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=check,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    (repo / ".backlog").mkdir()
    (repo / ".backlog" / "board.txt").write_text("board\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Initial commit")
    return repo


def _node_commit(
    ws_path: Path,
    *,
    message: str,
    task_id: str,
    run_id: str,
    node_id: str,
    attempt: int,
    exclude: tuple[str, ...] = (".backlog",),
) -> str | None:
    """Prototype of `GitWorktreeProvider.commit` for `commits.mode: per-node`."""
    add_args = ["add", "-A", "--", ".", *(f":!{p}" for p in exclude)]
    _git(ws_path, *add_args)
    merge_head = Path(_git(ws_path, "rev-parse", "--git-path", "MERGE_HEAD").stdout.strip())
    if not merge_head.is_absolute():
        merge_head = ws_path / merge_head
    staged = _git(ws_path, "diff", "--cached", "--quiet", check=False).returncode != 0
    if not staged and not merge_head.is_file():
        return None
    trailer = f"Dopflow: {task_id} | {run_id} | {node_id}#{attempt}"
    _git(ws_path, "commit", "-q", "--no-verify", "-m", message, "--trailer", trailer)
    return _git(ws_path, "rev-parse", "HEAD").stdout.strip()


def _parse_node_trailer(value: str) -> tuple[str | None, str, str | None, int | None]:
    """Prototype extension of `dopflow.audit._parse_trailer` for field 3 `<node>#<attempt>`."""
    parts = [p.strip() for p in value.split("|")]
    task_id = parts[0] or None if parts else None
    run_id = parts[1] if len(parts) > 1 else ""
    node_id: str | None = None
    attempt: int | None = None
    if len(parts) > 2:
        match = NODE_ATTEMPT_RE.fullmatch(parts[2])
        if match:
            node_id = match.group(1)
            attempt = int(match.group(2))
    return task_id, run_id, node_id, attempt


def test_per_node_commits_merge_landing_and_first_parent_history(tmp_path: Path) -> None:
    """Real-git prototype: node commits, merge-in conflict resolution, ancestor guard, --no-ff land, release."""
    repo = _init_repo(tmp_path)
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-TASK-1", "main")
    run_id = "20261215-0647-6a22"

    # Attempt 1: edits README.md and accidentally touches excluded .backlog/
    (ws.path / "README.md").write_text("base\nlane v1\n", encoding="utf-8")
    (ws.path / "feature.py").write_text("x = 1\n", encoding="utf-8")
    (ws.path / ".backlog" / "board.txt").write_text("stray edit\n", encoding="utf-8")
    c1 = _node_commit(
        ws.path,
        message="Add initial feature implementation",
        task_id="TASK-1",
        run_id=run_id,
        node_id="build/implement",
        attempt=1,
    )
    assert c1 is not None
    # Excluded .backlog change was not staged into the node commit
    assert ".backlog/board.txt" not in _git(ws.path, "show", "--name-only", "--format=", c1).stdout
    # Restore .backlog so the worktree stays clean for later release
    _git(ws.path, "checkout", "--", ".backlog/board.txt")

    # Take a review snapshot before attempt 2
    snap1 = provider.snapshot(ws, f"{run_id}/TASK-1/build-review-1")
    assert snap1 is not None

    # Attempt 2: fixes a review finding
    (ws.path / "feature.py").write_text("x = 2\n", encoding="utf-8")
    c2 = _node_commit(
        ws.path,
        message="Fix feature value after review",
        task_id="TASK-1",
        run_id=run_id,
        node_id="build/implement",
        attempt=2,
    )
    assert c2 is not None and c2 != c1

    # No-op attempt leaves no empty commit
    assert (
        _node_commit(
            ws.path,
            message="No edits made",
            task_id="TASK-1",
            run_id=run_id,
            node_id="build/implement",
            attempt=3,
        )
        is None
    )

    # Meanwhile main advances with a conflicting edit to README.md and an unrelated file
    (repo / "README.md").write_text("base\nupstream\n", encoding="utf-8")
    (repo / "upstream.txt").write_text("from base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Upstream change on main")
    base_tip = _git(repo, "rev-parse", "main").stdout.strip()

    # Ancestor guard must reject landing before base is merged into the lane
    assert _git(repo, "merge-base", "--is-ancestor", "HEAD", ws.branch or "", check=False).returncode != 0

    # Land merges base into the lane (`git merge --no-commit main`) and hits conflict
    merge_res = _git(ws.path, "merge", "--no-commit", "main", check=False)
    assert merge_res.returncode != 0

    # resolve-conflicts#1 resolves README.md keeping both intents and leaves commit to dopflow
    (ws.path / "README.md").write_text("base\nupstream\nlane v1\n", encoding="utf-8")
    c_res1 = _node_commit(
        ws.path,
        message="Resolve README conflict keeping both lines",
        task_id="TASK-1",
        run_id=run_id,
        node_id="resolve/resolve-conflicts",
        attempt=1,
    )
    assert c_res1 is not None
    # Resolution commit is a 2-parent merge commit (lane tip + main tip)
    parents = _git(ws.path, "rev-list", "--parents", "-n", "1", c_res1).stdout.strip().split()
    assert parents == [c_res1, c2, base_tip]

    # carry_snapshot and diff_stats still work across merge-in (no rebase required)
    carried = provider.carry_snapshot(ws, snap1, f"{run_id}/TASK-1/review-onto-base-1")
    assert carried is not None
    diff_since_review = _git(ws.path, "diff", "--name-only", carried, "HEAD").stdout.splitlines()
    assert "upstream.txt" not in diff_since_review
    assert "feature.py" in diff_since_review

    stats = provider.diff_stats(ws)
    assert stats is not None
    stat_paths = {p for p, _, _ in stats}
    assert stat_paths == {"README.md", "feature.py"}

    # resolve-conflicts#2 fixes a review finding as a separate follow-up commit (no amend)
    (ws.path / "feature.py").write_text("x = 3\n", encoding="utf-8")
    c_res2 = _node_commit(
        ws.path,
        message="Tighten feature value after resolve review",
        task_id="TASK-1",
        run_id=run_id,
        node_id="resolve/resolve-conflicts",
        attempt=2,
    )
    assert c_res2 is not None and c_res2 != c_res1

    # On attempt 2+, HEAD is single-parent so `HEAD^2` fails, while locating the latest merge
    # commit (`git rev-list --merges -n 1 HEAD`) still lists the base commits brought in
    assert _git(ws.path, "rev-parse", "--verify", "HEAD^2", check=False).returncode != 0
    latest_merge = _git(ws.path, "rev-list", "--merges", "-n", "1", "HEAD").stdout.strip()
    assert latest_merge == c_res1
    brought_in = _git(ws.path, "log", "--format=%s", f"{latest_merge}^1..{latest_merge}^2").stdout.splitlines()
    assert brought_in == ["Upstream change on main"]

    # Ancestor guard now passes because main (base_tip) is an ancestor of lane tip
    assert _git(repo, "merge-base", "--is-ancestor", "HEAD", ws.branch or "", check=False).returncode == 0

    # Land with --no-ff --no-commit + git commit --trailer (git merge has no --trailer flag and `-F -` is unsupported)
    task_message = "Add feature and merge README updates\n\nAdds feature.py and preserves upstream README lines."
    _git(repo, "merge", "--no-ff", "--no-commit", ws.branch or "")
    _git(
        repo,
        "commit",
        "-q",
        "--no-verify",
        "-m",
        task_message,
        "--trailer",
        f"Dopflow: TASK-1 | {run_id} | ✅ Approved-by: exit code 0",
    )
    landed_sha = _git(repo, "rev-parse", "main").stdout.strip()

    # Landed merge commit tree equals the gated lane tip tree
    assert _git(repo, "rev-parse", f"{landed_sha}^{{tree}}").stdout == _git(repo, "rev-parse", f"{c_res2}^{{tree}}").stdout

    # `git log --first-parent` shows only gated task merge commits, never intermediate node commits
    first_parent_subjects = _git(repo, "log", "--first-parent", "--format=%s", "main").stdout.splitlines()
    assert first_parent_subjects == [
        "Add feature and merge README updates",
        "Upstream change on main",
        "Initial commit",
    ]

    # Second-parent chain preserves every node commit with its `<node>#<attempt>` trailer
    node_trailers = _git(
        repo, "log", "--reverse", "--format=%(trailers:key=Dopflow,valueonly)", f"{landed_sha}^1..{landed_sha}^2"
    ).stdout.splitlines()
    parsed = [_parse_node_trailer(t) for t in node_trailers if t.strip()]
    assert parsed == [
        ("TASK-1", run_id, "build/implement", 1),
        ("TASK-1", run_id, "build/implement", 2),
        ("TASK-1", run_id, "resolve/resolve-conflicts", 1),
        ("TASK-1", run_id, "resolve/resolve-conflicts", 2),
    ]

    # evaluate-runs collector: `git show --first-parent -m --numstat` reports the task's net diff
    # stats on `--no-ff` merge commits (and on legacy single-parent commits) regardless of user config
    first_parent_numstat = _git(repo, "show", "--first-parent", "-m", "--numstat", "--format=", landed_sha).stdout
    numstat_files = {line.split("\t")[2] for line in first_parent_numstat.splitlines() if len(line.split("\t")) == 3}
    assert numstat_files == {"README.md", "feature.py"}
    single_parent_numstat = _git(repo, "show", "--first-parent", "-m", "--numstat", "--format=", c1).stdout
    single_files = {line.split("\t")[2] for line in single_parent_numstat.splitlines() if len(line.split("\t")) == 3}
    assert single_files == {"README.md", "feature.py"}

    # Lane release cleans up worktree and branch cleanly after --no-ff merge
    release = provider.release(ws)
    assert release.released is True
    assert not ws.path.exists()


def test_trailer_parser_is_backward_and_forward_compatible() -> None:
    """Existing `audit._parse_trailer` reads new node trailers; extended parser distinguishes nodes from jokes."""
    run_id = "20261215-0647-6a22"
    node_val = f"TASK-0215 | {run_id} | build/implement#2"
    joke_val = f"TASK-0215 | {run_id} | 🤖 Reviewed-by: an agent who read the diff, unlike some humans"
    minimal_val = f"TASK-0215 | {run_id}"
    no_task_val = f" | {run_id} | build/verify-repair#1"

    # Existing audit._parse_trailer already reads task and run from all forms
    assert _parse_trailer(node_val) == (["TASK-0215"], run_id)
    assert _parse_trailer(joke_val) == (["TASK-0215"], run_id)
    assert _parse_trailer(minimal_val) == (["TASK-0215"], run_id)
    assert _parse_trailer(no_task_val) == ([], run_id)

    # Extended parser extracts (node, attempt) only for valid `<flow>/<step>#<attempt>` values
    assert _parse_node_trailer(node_val) == ("TASK-0215", run_id, "build/implement", 2)
    assert _parse_node_trailer(joke_val) == ("TASK-0215", run_id, None, None)
    assert _parse_node_trailer(minimal_val) == ("TASK-0215", run_id, None, None)
    assert _parse_node_trailer(no_task_val) == (None, run_id, "build/verify-repair", 1)


def test_adr_0008_and_spike_cover_decisions_readers_and_follow_up_tasks() -> None:
    """ADR-0008 is registered in zensical.toml and README.md, follows doc style, and covers TASK-0215 ACs."""
    assert ADR_PATH.is_file(), f"Missing {ADR_PATH}"
    assert SPIKE_PATH.is_file(), f"Missing {SPIKE_PATH}"

    adr = ADR_PATH.read_text(encoding="utf-8")
    spike = SPIKE_PATH.read_text(encoding="utf-8")

    # One sentence per line in ADR-0008 (excluding fenced blocks and headings)
    fenced = False
    for line in adr.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced and line.strip() and not line.startswith("#") and not line.startswith("|"):
            bare = _LINK_TARGET.sub("]", _CODE_SPAN.sub("x", _LIST_NUMBER.sub("", line)))
            assert not _SECOND_SENTENCE.search(bare), f"ADR-0008: more than one sentence: {line}"

    # AC #1: node commit source, message + fallback, trailer, merge landing + --no-ff + commit.message, TASK-0213
    for required in (
        "per-node",
        "WorkspaceProvider",
        "summary",
        "Dopflow:",
        "--no-ff",
        "commit.message",
        "--first-parent",
        "TASK-0213",
        "TASK-0209",
    ):
        assert required in adr, f"ADR-0008 missing {required!r}"

    # AC #2: readers that change and backward compatibility
    for reader in ("dop audit", "dop report", "evaluate-runs", "wave-pr.py"):
        assert reader in adr, f"ADR-0008 missing reader {reader!r}"

    # Premise check against ADR-0001, ADR-0005, ADR-0007
    for ref in ("0001-architecture.md", "0005-wave-model.md", "0007-audit-and-telemetry.md"):
        assert ref in adr, f"ADR-0008 missing reference {ref!r}"

    # Registered in zensical.toml nav and README.md Architecture list
    nav_text = (ROOT / "zensical.toml").read_text(encoding="utf-8")
    project = tomllib.loads(nav_text)["project"]
    arch = next(entry["Architecture"] for entry in project["nav"] if isinstance(entry, dict) and "Architecture" in entry)
    assert "adr/0008-node-commits-and-merge-landing.md" in arch
    assert "docs/adr/0008-node-commits-and-merge-landing.md" in (ROOT / "README.md").read_text(encoding="utf-8")

    # Spike carries ready-to-file follow-up task specs, each with premises and `--ac` flags
    assert "## Follow-up tasks" in spike
    assert spike.count("Premises:") >= 5
    assert "git rev-list --merges -n 1 HEAD" in adr
    assert "git rev-list --merges -n 1 HEAD" in spike
    create_blocks = spike.split("BACKLOG_CWD=$PWD backlog task create")[1:]
    assert len(create_blocks) == 5
    for block in create_blocks:
        assert "--ac " in block, "Every ready-to-run backlog task create command must carry --ac flags"
