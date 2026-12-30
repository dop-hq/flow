"""Git worktree WorkspaceProvider with create-only keeping under `refs/dop/kept/*`.

Snapshots (`refs/dop/snapshots/*`) record the workspace state at the end of a node attempt, built
the same create-only way, so a later prompt can diff against them. After the lane is rebased onto a
moved base, `carry_snapshot` moves a snapshot onto the new base, so a diff against it shows the
lane's own change and not the base's. `checkout_copy` builds a disposable checkout of a lane from
such a snapshot, for read-only nodes whose writes must not reach the lane.

Invariants:
- never `git stash` (the stash list is shared across worktrees);
- showing a diff only reads: a temporary index and object directory take what git has to write,
  and the calls go through `read_only_git`, as those of `diff_stats` do, so they start no program the
  git configuration names;
- keeping only ever *creates* refs (`git update-ref <ref> <sha> ""` fails on an existing ref);
- a reset (`reset --hard` + `clean -fd`) happens only after keeping succeeded;
- a restore changes the lane only after keeping succeeded, as a reset does;
- dropping commits moves the lane only after keeping succeeded and every other commit replayed, and
  leaves uncommitted work in place (`git reset --keep`);
- a release removes only a clean worktree whose HEAD the base contains, and deletes its branch with
  `git branch -d`; snapshot and keep refs stay.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from dopflow.plugin import FileChange, LaneDiff, LaneRelease, Workspace, read_only_git

KEEP_PREFIX = "refs/dop/kept"
_LEGACY_KEEP_PREFIX = "refs/dop/parked"
SNAPSHOT_PREFIX = "refs/dop/snapshots"


class GitError(RuntimeError):
    """A git command failed."""


class KeepError(RuntimeError):
    """The worktree state could not be kept; nothing was reset."""


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


GitCommand = Callable[[Sequence[str], Path, dict[str, str] | None], GitResult]


def default_git_command(args: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> GitResult:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env={**os.environ, **env} if env else None,
        capture_output=True,
        text=True,
        check=False,
        start_new_session=True,  # a Ctrl-C in the terminal must not break off a running command
    )
    return GitResult(proc.returncode, proc.stdout, proc.stderr)


@dataclass(frozen=True)
class WorktreeState:
    """Read-only description of a lane's worktree (for `dop plan`)."""

    lane: str
    path: Path
    exists: bool
    branch: str | None = None
    head: str | None = None
    dirty: bool = False
    ahead_of_base: int | None = None


def _numstat(out: str) -> list[tuple[str, int, int]]:
    """`(path, added, deleted)` per record of `git diff --numstat -z`; a binary file counts 0 lines."""
    stats: list[tuple[str, int, int]] = []
    for rec in filter(None, out.split("\0")):
        added, deleted, path = rec.split("\t", 2)
        stats.append((path, int(added) if added.isdigit() else 0, int(deleted) if deleted.isdigit() else 0))
    return stats


_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-renames", "--submodule=short")
"""A diff that runs no diff driver, names no rename and gives a submodule as its commits."""


def _worktrees(porcelain: str) -> set[Path]:
    """The worktrees `git worktree list --porcelain` names."""
    return {Path(line[len("worktree ") :]).resolve() for line in porcelain.splitlines() if line.startswith("worktree ")}


def _safe(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.") or "unit"


class GitWorktreeProvider:
    """`WorkspaceProvider` creating one git worktree per lane under `<repo>/.dopflow/worktrees/`."""

    name = "git-worktree"
    contract_version = "4.16"  # dopflow.plugin contract this adapter is built against

    def __init__(
        self,
        repo: Path,
        *,
        worktrees_root: Path | None = None,
        branch_prefix: str = "dop/",
        git: GitCommand | None = None,
    ) -> None:
        self.repo = repo.resolve()
        self.worktrees_root = (worktrees_root or self.repo / ".dopflow" / "worktrees").resolve()
        self.branch_prefix = branch_prefix
        self.git: GitCommand = git or default_git_command

    @classmethod
    def from_repo(cls, repo: Path, worktrees_root: Path | None = None) -> GitWorktreeProvider:
        """Lanes as worktrees of `repo` under `worktrees_root`, default `<repo>/.dopflow/worktrees/`."""
        return cls(repo, worktrees_root=worktrees_root)

    def main_checkout(self) -> Path | None:
        """The repository's main checkout: the parent of `git rev-parse --git-common-dir`, the same
        for the main checkout and every linked worktree. None when git names no `.git` directory
        (not a repository, a bare repository, a submodule)."""
        common = self._out(["rev-parse", "--git-common-dir"])
        if not common:
            return None
        common_dir = Path(common)
        if not common_dir.is_absolute():
            common_dir = self.repo / common_dir
        common_dir = common_dir.resolve()
        return common_dir.parent if common_dir.name == ".git" else None

    # -------------------------------------------------------------- git helpers

    def _run(self, args: Sequence[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> GitResult:
        return self.git(list(args), cwd or self.repo, env)

    def _must(self, args: Sequence[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        res = self._run(args, cwd, env)
        if res.returncode != 0:
            tail = (res.stderr or res.stdout).strip().splitlines()[-5:]
            raise GitError(f"git {' '.join(args)} failed: {' | '.join(tail)}")
        return res.stdout.strip()

    def _out(self, args: Sequence[str], cwd: Path | None = None) -> str | None:
        res = self._run(args, cwd)
        return res.stdout.strip() if res.returncode == 0 else None

    def rev_parse(self, ref: str, cwd: Path | None = None) -> str | None:
        return self._out(["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], cwd) or None

    def _ref_sha(self, ref: str, cwd: Path | None = None) -> str | None:
        return self._out(["rev-parse", "-q", "--verify", ref], cwd) or None

    def _registered_worktrees(self) -> set[Path]:
        return _worktrees(self._out(["worktree", "list", "--porcelain"]) or "")

    def _checkout_of(self, ref: str) -> Path | None:
        """The worktree that has branch `ref` checked out, or None."""
        name = ref.removeprefix("refs/heads/")
        out = self._out(["worktree", "list", "--porcelain"]) or ""
        path: Path | None = None
        for line in out.splitlines():
            if line.startswith("worktree "):
                path = Path(line[len("worktree ") :])
            elif line == f"branch refs/heads/{name}" and path is not None and path.exists():
                return path
        return None

    def _ensure_excluded(self) -> None:
        """Keep dopflow's runtime directories (`.dopflow/runs/`, `.dopflow/worktrees/`) out of the
        main checkout's `git status`, leaving tracked config under `.dopflow/` visible to git."""
        common = self._out(["rev-parse", "--git-common-dir"])
        if not common:
            return
        common_dir = Path(common)
        if not common_dir.is_absolute():
            common_dir = (self.repo / common_dir).resolve()
        exclude = common_dir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
        # Replace a legacy broad `.dopflow/` exclude so project config in `.dopflow/` can be tracked.
        new_lines = [line for line in lines if line != ".dopflow/"]
        for entry in (".dopflow/runs/", ".dopflow/worktrees/"):
            if entry not in new_lines:
                new_lines.append(entry)
        if new_lines != lines:
            exclude.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    def lane_path(self, lane: str) -> Path:
        return self.worktrees_root / _safe(lane)

    def lane_branch(self, lane: str) -> str:
        return f"{self.branch_prefix}{_safe(lane)}"

    def _workspace_env(self, path: Path) -> dict[str, str]:
        """Environment for node processes in a worktree: stop git from walking out of the worktree
        or `.dopflow/` into the base repository's `.git`."""
        ceilings: list[str] = []
        for candidate in (path.resolve().parent, self.repo / ".dopflow"):
            text = str(candidate)
            if text not in ceilings:
                ceilings.append(text)
        return {"GIT_CEILING_DIRECTORIES": os.pathsep.join(ceilings)}

    # -------------------------------------------------------------- protocol

    def acquire(self, lane: str, base_ref: str) -> Workspace:
        """Return the lane's worktree, creating it from `base_ref` when absent (an existing one is reused)."""
        path = self.lane_path(lane)
        branch = self.lane_branch(lane)
        base_sha = self.rev_parse(base_ref)
        if base_sha is None:
            raise GitError(f"base ref '{base_ref}' does not resolve to a commit")
        base_name = self.base_name(base_ref)
        if path.resolve() in self._registered_worktrees() and path.exists():
            current = self._out(["symbolic-ref", "-q", "--short", "HEAD"], path)
            # a rebase in progress detaches HEAD: the lane's branch stays its own
            return Workspace(
                lane=lane,
                path=path,
                branch=current or branch,
                base_ref=base_sha,
                base_name=base_name,
                base_dir=self.repo,
                env=self._workspace_env(path),
            )
        self._ensure_excluded()
        self._run(["worktree", "prune"])
        path.parent.mkdir(parents=True, exist_ok=True)
        if self._ref_sha(f"refs/heads/{branch}"):
            self._must(["worktree", "add", str(path), branch])
        else:
            self._must(["worktree", "add", "-b", branch, str(path), base_sha])
        return Workspace(
            lane=lane,
            path=path,
            branch=branch,
            base_ref=base_sha,
            base_name=base_name,
            base_dir=self.repo,
            env=self._workspace_env(path),
        )

    def has_lane(self, lane: str) -> bool | None:
        """Whether the lane's branch exists, with or without a worktree of it; None when git cannot
        tell."""
        res = self._run(["show-ref", "--verify", "--quiet", f"refs/heads/{self.lane_branch(lane)}"])
        return {0: True, 1: False}.get(res.returncode)

    def check_branch_target(self, branch: str) -> None:
        """Raise `GitError` when `branch` is checked out in the base checkout (`self.repo`)."""
        existing = self._checkout_of(branch)
        if existing is not None and existing.resolve() == self.repo:
            raise GitError(
                f"integration branch '{branch}' is checked out in the base checkout {self.repo}; "
                "choose a branch name not checked out there"
            )

    def acquire_branch(self, branch: str, base_ref: str) -> Workspace:
        """Return a worktree checked out on `branch`, creating the branch from `base_ref` when
        absent and reusing an existing worktree of `branch`. An existing branch needs no `base_ref`
        that resolves. Refuses when `branch` is checked out in the base checkout (`self.repo`), so
        landing never touches the base checkout."""
        self.check_branch_target(branch)
        base_sha = self.rev_parse(base_ref)
        exists = self._ref_sha(f"refs/heads/{branch}") is not None
        if base_sha is None and not exists:
            raise GitError(f"base ref '{base_ref}' does not resolve to a commit")
        base_name = self.base_name(base_ref)
        lane = f"branch-{_safe(branch)}"
        existing = self._checkout_of(branch)
        if existing is not None:
            return Workspace(
                lane=lane,
                path=existing,
                branch=branch,
                base_ref=base_sha,
                base_name=base_name,
                base_dir=self.repo,
                env=self._workspace_env(existing),
            )
        path = self.worktrees_root / lane
        self._ensure_excluded()
        self._run(["worktree", "prune"])
        path.parent.mkdir(parents=True, exist_ok=True)
        if exists:
            self._must(["worktree", "add", str(path), branch])
        else:
            self._must(["worktree", "add", "-b", branch, str(path), str(base_sha)])
        return Workspace(
            lane=lane,
            path=path,
            branch=branch,
            base_ref=base_sha,
            base_name=base_name,
            base_dir=self.repo,
            env=self._workspace_env(path),
        )

    def base_name(self, base_ref: str) -> str:
        """`base_ref` as a name that follows the base as it moves: `HEAD` becomes the branch the
        main checkout is on (its commit when detached); any other ref stays as given."""
        if base_ref != "HEAD":
            return base_ref
        return self._out(["symbolic-ref", "-q", "--short", "HEAD"]) or self.rev_parse("HEAD") or base_ref

    def describe(self, lane: str, base_ref: str | None = None) -> WorktreeState:
        """Read-only state of the lane's worktree."""
        path = self.lane_path(lane)
        if not (path.exists() and path.resolve() in self._registered_worktrees()):
            return WorktreeState(lane=lane, path=path, exists=False, branch=self.lane_branch(lane))
        status = self._out(["status", "--porcelain", "--untracked-files=normal"], path)
        ahead: int | None = None
        if base_ref:
            count = self._out(["rev-list", "--count", f"{base_ref}..HEAD"], path)
            ahead = int(count) if count and count.isdigit() else None
        return WorktreeState(
            lane=lane,
            path=path,
            exists=True,
            branch=self._out(["rev-parse", "--abbrev-ref", "HEAD"], path),
            head=self._out(["rev-parse", "HEAD"], path),
            dirty=bool(status),
            ahead_of_base=ahead,
        )

    def create_keep_ref(self, base: str, sha: str, cwd: Path | None = None) -> str:
        """Create `base` (or `base-2`, `base-3`, …) pointing at `sha` without ever overwriting a ref.

        A ref that already holds `sha` is reused.
        """
        for n in range(1, 100):
            ref = base if n == 1 else f"{base}-{n}"
            at = self._ref_sha(ref, cwd)
            if at == sha:
                return ref
            if at is not None:
                continue
            res = self._run(["update-ref", ref, sha, ""], cwd)
            if res.returncode == 0 and self._ref_sha(ref, cwd) == sha:
                return ref
        raise KeepError(f"no free keep ref under {base}")

    def kept_refs(self, cwd: Path | None = None) -> list[str]:
        """List kept refs under `refs/dop/kept/*` and any pre-existing `refs/dop/parked/*`."""
        out = self._out(
            ["for-each-ref", "--format=%(refname)", f"{KEEP_PREFIX}/", f"{_LEGACY_KEEP_PREFIX}/"],
            cwd,
        )
        return [line for line in (out or "").splitlines() if line]

    def _state_commit(self, ws: Workspace, message: str) -> tuple[str, str]:
        """`(commit, tree)` of tracked + untracked work on top of HEAD, built in a temporary index.

        The lane's own index and working tree stay untouched.
        """
        with tempfile.TemporaryDirectory(prefix="dop-idx-") as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            head = self.rev_parse("HEAD", ws.path)
            if head:
                self._must(["read-tree", "HEAD"], ws.path, env)
            self._must(["add", "-A"], ws.path, env)
            tree = self._must(["write-tree"], ws.path, env)
            parent = ["-p", head] if head else []
            commit = self._must(["commit-tree", tree, *parent, "-m", message], ws.path, {**env, **_IDENTITY})
        return commit, tree

    def _keep_wip(self, ws: Workspace, label: str) -> str | None:
        """Commit tracked + untracked changes onto `refs/dop/kept/<label>-wip` via a temporary index."""
        status = self._run(["status", "--porcelain", "--untracked-files=normal"], ws.path)
        if status.returncode != 0:
            raise KeepError(f"git status failed: {status.stderr.strip()}")
        if not status.stdout.strip():
            return None
        try:
            commit, tree = self._state_commit(ws, f"dop: uncommitted state of {label}")
        except GitError as exc:
            raise KeepError(str(exc)) from exc
        for ref in self.kept_refs(ws.path):
            if re.search(r"-wip(?:-\d+)?$", ref) and self._out(["rev-parse", f"{ref}^{{tree}}"], ws.path) == tree:
                return ref
        return self.create_keep_ref(f"{KEEP_PREFIX}/{_safe(label)}-wip", commit, ws.path)

    def diff_stats(self, ws: Workspace) -> list[tuple[str, int, int]] | None:
        """`(path, added, deleted)` per file the lane changed since it forked from its base:
        committed, uncommitted and untracked alike (a binary file counts 0 lines). The fork point is
        where HEAD meets the base as it stands now, so a rebase or a moved base does not count the
        base's own commits. None when there is no base commit or git fails."""
        base = ws.base_name or ws.base_ref
        if not base:
            return None
        fork = _read_line(["merge-base", "HEAD", base], ws.path) or ws.base_ref
        if not fork:
            return None
        try:
            tree = self._work_tree(ws)
            out = _read_git(["diff", *_DIFF_FLAGS, "--numstat", "-z", fork, tree], ws.path)
        except GitError:
            return None
        return _numstat(out)

    def lane_diff(self, lane: str, base_commit: str | None, base_name: str | None) -> LaneDiff | None:
        """The lane's commits, uncommitted and new files against the base its run started from
        (the fork from `base_name` after a rebase onto it); None without a worktree of the lane."""
        path = self.lane_path(lane)
        listed = _read_line(["worktree", "list", "--porcelain"], self.repo) or ""
        if not (path.is_dir() and path.resolve() in _worktrees(listed)):
            return None
        head = _read_commit("HEAD", path)
        start = _read_commit(base_commit, path) if base_commit else None
        fork = _read_line(["merge-base", "HEAD", base_name], path) if base_name else None
        # a fork that is HEAD says the base holds the whole lane, which tells nothing about its start
        rebased = fork is not None and fork != head and start is not None
        if rebased and _git_bytes(["merge-base", "--is-ancestor", str(start), str(fork)], path).returncode == 0:
            start = fork
        base = start or fork
        if base is None:
            raise GitError(f"the base of the lane {path} does not resolve")
        with tempfile.TemporaryDirectory(prefix="dop-diff-") as tmp:
            objects = _read_git(["rev-parse", "--path-format=absolute", "--git-path", "objects"], path).strip()
            index = Path(_read_git(["rev-parse", "--path-format=absolute", "--git-path", "index"], path).strip())
            copy = Path(tmp) / "index"
            if index.is_file():
                # with its mtime: git compares it with a file's to tell a change within one second
                shutil.copy2(index, copy)
            (Path(tmp) / "objects").mkdir()
            env = {
                "GIT_INDEX_FILE": str(copy),
                "GIT_OBJECT_DIRECTORY": str(Path(tmp) / "objects"),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alternate_entry(objects),
            }
            # a file the agent removes or locks meanwhile must not cost the rest of the diff
            added = _git_bytes(["add", "-A", "--ignore-errors"], path, env)
            problem = added.stderr.decode("utf-8", "replace").strip() if added.returncode != 0 else ""
            return self._diff_of(base, None, path, env, problem=problem)

    def commit_diff(self, commit: str) -> LaneDiff | None:
        """`commit` against its first parent; None when the repository does not hold it."""
        sha = _read_commit(commit, self.repo)
        if sha is None:
            return None
        parent = _read_commit(f"{sha}^1", self.repo) or _read_git(["hash-object", "-t", "tree", os.devnull], self.repo).strip()
        subject = _read_git(["log", "-1", "--format=%s", sha, "--"], self.repo).strip()
        return self._diff_of(parent, sha, self.repo, {}, subject=subject)

    def _diff_of(
        self, base: str, target: str | None, cwd: Path, env: dict[str, str], *, subject: str = "", problem: str = ""
    ) -> LaneDiff:
        """`base` against `target`, or against the index of `env` when `target` is None."""
        ends = [base, target] if target else ["--cached", base]
        flags = ["--no-color", *_DIFF_FLAGS]
        numstat = _read_git(["diff", *flags, "--numstat", "-z", *ends, "--"], cwd, env)
        files = []
        for record in filter(None, numstat.split("\0")):
            added, deleted, path = record.split("\t", 2)
            files.append(
                FileChange(
                    path=path,
                    added=int(added) if added.isdigit() else None,
                    deleted=int(deleted) if deleted.isdigit() else None,
                )
            )
        patch = _read_git(["diff", *flags, "--src-prefix=a/", "--dst-prefix=b/", *ends, "--"], cwd, env)
        return LaneDiff(base=base, files=files, patch=patch, subject=subject, problem=problem)

    def commit_stats(self, ws: Workspace, since: str, head: str) -> list[tuple[str, int, int]] | None:
        """`(path, added, deleted)` per file the commits from `since` to `head` change (a binary file
        counts 0 lines). None when `head` does not build on `since` (a rebase replaced it) or git fails."""
        if self._run(["merge-base", "--is-ancestor", since, head], ws.path).returncode != 0:
            return None
        try:
            out = self._must(["diff", "--numstat", "--no-renames", "-z", since, head], ws.path)
        except GitError:
            return None
        return _numstat(out)

    def _index_path(self, ws: Workspace) -> Path:
        return Path(self._must(["rev-parse", "--path-format=absolute", "--git-path", "index"], ws.path))

    def _saved_index(self, snapshot: str) -> Path:
        """Where the index of snapshot commit `snapshot` is kept, under the repository's git directory."""
        common = self._must(["rev-parse", "--path-format=absolute", "--git-common-dir"])
        return Path(common) / "dop" / "index" / snapshot

    def _work_tree(self, ws: Workspace) -> str:
        """Tree of the lane's files, tracked and untracked, built in a copy of its index (which keeps
        the stat data, so unchanged files are not hashed again); no commit object is written."""
        index = Path(_read_git(["rev-parse", "--path-format=absolute", "--git-path", "index"], ws.path).strip())
        with tempfile.TemporaryDirectory(prefix="dop-idx-") as tmp:
            copy = Path(tmp) / "index"
            if index.is_file():
                shutil.copyfile(index, copy)
            env = {"GIT_INDEX_FILE": str(copy)}
            _read_git(["add", "-A"], ws.path, env)
            return _read_git(["write-tree"], ws.path, env).strip()

    def head(self, ws: Workspace) -> str | None:
        """`git rev-parse HEAD` in `ws.path`; None when it does not resolve."""
        return self.rev_parse("HEAD", ws.path)

    def dirty(self, ws: Workspace) -> bool | None:
        """Whether `ws.path` holds uncommitted changes (staged, unstaged or untracked); None when git fails."""
        status = self._run(["status", "--porcelain", "--untracked-files=normal"], ws.path)
        if status.returncode != 0:
            return None
        return bool(status.stdout.strip())

    def contains(self, ws: Workspace, commit: str) -> bool:
        """Whether `commit` is reachable from `HEAD` in `ws.path` (`git merge-base --is-ancestor`)."""
        return self._run(["merge-base", "--is-ancestor", commit, "HEAD"], ws.path).returncode == 0

    def snapshot(self, ws: Workspace, label: str) -> str | None:
        """Create-only ref `refs/dop/snapshots/<label>` to the workspace state, committed and uncommitted.

        `label` may hold `/`-separated parts. Returns None when git cannot build the snapshot.
        """
        parts = [_safe(p) for p in label.split("/") if p]
        try:
            commit, _ = self._state_commit(ws, f"dop: snapshot {label}\n\n{_CHECKOUT_KEY}: {self._checkout_state(ws)}")
            # unmerged entries live in the index only, no tree holds them: `restore` needs the file
            if self._out(["ls-files", "--unmerged"], ws.path):
                saved = self._saved_index(commit)
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self._index_path(ws), saved)
            return self.create_keep_ref(f"{SNAPSHOT_PREFIX}/{'/'.join(parts)}", commit, ws.path)
        except (GitError, KeepError, OSError):
            return None

    def checkout_copy(self, ws: Workspace, label: str) -> Workspace:
        """A disposable checkout of the lane: a detached worktree in a temporary directory.

        The copy stands on the lane's HEAD; its working tree holds the lane's snapshot
        (`refs/dop/snapshots/<label>`, tracked and untracked work), its index the lane's HEAD. So
        `git status` and `git diff <base>` show the same change in the copy as in the lane; a file
        untracked in the lane is untracked in the copy. Ignored files are not copied. Nothing the
        copy's processes write reaches the lane's files; `remove_copy` deletes it.
        """
        head = self.rev_parse("HEAD", ws.path)
        if head is None:
            raise GitError(f"the lane's HEAD in {ws.path} does not resolve")
        snap = self.snapshot(ws, label)
        if snap is None:
            raise GitError(f"could not snapshot {ws.path}")
        path = Path(tempfile.mkdtemp(prefix=f"dop-copy-{_safe(ws.lane)}-"))
        copy = Workspace(
            lane=ws.lane,
            path=path,
            branch=ws.branch,
            base_ref=ws.base_ref,
            base_name=ws.base_name,
            base_dir=ws.base_dir,
            env=self._workspace_env(path),
        )
        try:
            self._must(["worktree", "add", "--detach", str(path), head])
            self._must(["read-tree", "-m", "-u", "HEAD", snap], path)
            self._must(["reset", "-q"], path)
        except GitError:
            self.remove_copy(copy)
            raise
        return copy

    def remove_copy(self, copy: Workspace) -> None:
        """Delete a checkout made by `checkout_copy`: its directory and its worktree registration."""
        self._run(["worktree", "remove", "--force", "--force", str(copy.path)])
        shutil.rmtree(copy.path, ignore_errors=True)
        self._run(["worktree", "prune"])

    def carry_snapshot(self, ws: Workspace, ref: str, label: str) -> str | None:
        """Move snapshot `ref` onto the base the lane now stands on, when a rebase moved it.

        Old base: where `ref` forks from the base; new base: where the lane's HEAD forks from it.
        When they differ, the snapshot's change since the old base is merged onto the new base
        (`git merge-tree`; a conflicting file keeps its markers) and kept under a create-only ref
        `refs/dop/snapshots/<label>`, which is returned. None when the base did not move, when the
        base contains the lane's HEAD (the lane landed, or a rebase has not replayed a commit yet)
        or when git cannot build it.
        """
        base = ws.base_name or ws.base_ref
        if not base:
            return None
        old = self._out(["merge-base", ref, base], ws.path)
        new = self._out(["merge-base", "HEAD", base], ws.path)
        head = self.rev_parse("HEAD", ws.path)
        if not old or not new or not head or old == new:
            return None
        if new == head:  # the base contains the whole lane (it landed, or no commit is replayed yet)
            return None
        res = self._run(["merge-tree", "--write-tree", f"--merge-base={old}", new, ref], ws.path)
        tree = res.stdout.split("\n", 1)[0].strip()
        if res.returncode not in (0, 1) or not tree:
            return None
        parts = [_safe(p) for p in label.split("/") if p]
        try:
            commit = self._must(["commit-tree", tree, "-p", head, "-m", f"dop: snapshot {label}"], ws.path, _IDENTITY)
            return self.create_keep_ref(f"{SNAPSHOT_PREFIX}/{'/'.join(parts)}", commit, ws.path)
        except (GitError, KeepError):
            return None

    def keep(self, ws: Workspace, label: str) -> list[str]:
        """Keep commits beyond the base and uncommitted work on create-only refs; return the refs."""
        refs: list[str] = []
        head = self.rev_parse("HEAD", ws.path)
        if head is None:
            raise KeepError("worktree HEAD does not resolve")
        if ws.base_ref is None or head != self.rev_parse(ws.base_ref, ws.path):
            refs.append(self.create_keep_ref(f"{KEEP_PREFIX}/{_safe(label)}", head, ws.path))
        wip = self._keep_wip(ws, label)
        if wip:
            refs.append(wip)
        return refs

    def reset(self, ws: Workspace, base_ref: str, label: str) -> list[str]:
        """Keep, then hard-reset the lane to `base_ref`. If keeping fails, nothing is reset."""
        target = self.rev_parse(base_ref, ws.path)
        if target is None:
            raise GitError(f"base ref '{base_ref}' does not resolve to a commit")
        refs = self.keep(ws, label)  # raises KeepError -> no reset
        self._must(["reset", "--hard", target], ws.path)
        self._must(["clean", "-fd"], ws.path)
        return refs

    def _checkout_state(self, ws: Workspace) -> str:
        """What the lane's HEAD is on (its branch, or `detached`), and the merge, cherry-pick,
        revert or rebase step in progress: what `restore` cannot bring back once it changed."""
        state = [self._out(["symbolic-ref", "-q", "HEAD"], ws.path) or "detached"]
        for ref in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            if sha := self._ref_sha(ref, ws.path):
                state.append(f"{ref}={sha}")
        for name in ("rebase-merge/onto", "rebase-merge/msgnum", "rebase-apply/next"):
            at = self._out(["rev-parse", "--path-format=absolute", "--git-path", name], ws.path)
            if at and Path(at).is_file():
                state.append(f"{name}={Path(at).read_text(encoding='utf-8').strip()}")
        return " ".join(state)

    def restore(self, ws: Workspace, ref: str, label: str) -> list[str]:
        """Keep, then bring the lane back to the state snapshot `ref` holds: HEAD on the commit it
        was taken on, its uncommitted and untracked work as such again (nothing staged, except
        where it was taken with unmerged entries: then the index comes back as it was). Refuses,
        changing nothing, when the lane stands on another branch than then or a merge or rebase
        began, moved on or ended since. If keeping fails, nothing changes either."""
        snap = self.rev_parse(ref, ws.path)
        head = self.rev_parse(f"{ref}^1", ws.path)
        if snap is None or head is None:
            raise GitError(f"snapshot '{ref}' does not resolve to a commit with a parent")
        message = self._must(["log", "-1", "--format=%B", snap], ws.path)
        then = next(
            (line.split(": ", 1)[1] for line in message.splitlines() if line.startswith(f"{_CHECKOUT_KEY}: ")),
            None,
        )
        now = self._checkout_state(ws)
        if then != now:
            raise GitError(f"the lane {ws.path} is on '{now}', the snapshot was taken on '{then}'")
        refs = self.keep(ws, label)  # raises KeepError -> nothing changes
        self._must(["update-ref", "HEAD", head], ws.path)
        self._must(["read-tree", "--reset", "-u", snap], ws.path)
        self._must(["clean", "-fd"], ws.path)
        saved = self._saved_index(snap)
        if saved.is_file():
            shutil.copyfile(saved, self._index_path(ws))
        else:
            self._must(["read-tree", head], ws.path)
        return refs

    def commits_beyond_base(self, ws: Workspace, ref: str = "HEAD") -> list[str]:
        """The commits `ref` reaches and the base (`ws.base_ref`) does not, parents first; none for
        a `ref` that does not resolve."""
        tip = self.rev_parse(ref, ws.path)
        if tip is None or not ws.base_ref:
            return []
        return self._must(["rev-list", "--reverse", "--topo-order", tip, f"^{ws.base_ref}"], ws.path).split()

    def drop_commits(self, ws: Workspace, commits: list[str], label: str) -> list[str]:
        """Rebuild the lane as its base plus its other commits, without `commits`, and return the
        refs that keep the lane as it stood. The other commits are replayed as objects first
        (`git merge-tree`), so a merge commit among them, one that does not apply or an uncommitted
        change in the way raises `GitError` with the lane unchanged."""
        branch = self.lane_branch(ws.lane)
        if self._out(["symbolic-ref", "-q", "--short", "HEAD"], ws.path) != branch:
            raise GitError(f"the worktree {ws.path} is not on {branch}")
        new = self.rev_parse(ws.base_ref or "", ws.path)
        if new is None:
            raise GitError(f"the base of {ws.path} does not resolve")
        dropped = set(commits)
        for commit in self.commits_beyond_base(ws):
            if commit not in dropped:
                new = self._replay(ws, commit, new)
        refs = self.keep(ws, label)  # raises KeepError -> nothing changes
        self._must(["reset", "--keep", new], ws.path)
        return refs

    def _replay(self, ws: Workspace, commit: str, onto: str) -> str:
        """The change of `commit` as a commit on `onto`, with its author, committer and message;
        `onto` itself when it holds that change already."""
        short = commit[:12]
        if len(self._must(["rev-list", "--parents", "-1", commit], ws.path).split()) != 2:
            raise GitError(f"commit {short} is no commit with one parent and cannot be replayed")
        res = self._run(["merge-tree", "--write-tree", f"--merge-base={commit}^", onto, commit], ws.path)
        if res.returncode != 0:
            raise GitError(f"commit {short} does not apply without the commits left out")
        tree = res.stdout.split("\n", 1)[0].strip()
        if tree == self._must(["rev-parse", f"{onto}^{{tree}}"], ws.path):
            return onto
        form = "%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%B"
        fields = self._must(["log", "-1", "--date=raw", f"--format={form}", commit], ws.path).split("\0", 5)
        env = dict(zip(_COMMIT_IDENTITY, fields, strict=False))
        return self._must(["commit-tree", tree, "-p", onto, "-m", fields[5]], ws.path, env)

    def landing_branch(self, base_name: str) -> str | None:
        """The branch of the base checkout a landing on `base_name` writes: `base_name` itself when
        it is a local branch, else (`HEAD`, a tag, a commit) the branch the base checkout is on;
        None for a detached HEAD."""
        for name in (base_name, "HEAD"):
            full = self._out(["rev-parse", "--symbolic-full-name", name]) or ""
            if full.startswith("refs/heads/"):
                return full.removeprefix("refs/heads/")
        return None

    def landing_checkout(self, branch: str | None) -> Path | None:
        """The checkout a landing on `branch` writes: the worktree that has it checked out; for
        None, a detached base, the base checkout while its HEAD is detached. None when there is none."""
        if branch is None:
            return None if self._out(["symbolic-ref", "-q", "HEAD"]) else self.repo
        checkout = self._checkout_of(branch)
        return self.repo if checkout is not None and checkout.resolve() == self.repo else checkout

    def release(self, ws: Workspace) -> LaneRelease:
        """Remove the lane's worktree and branch when the worktree is clean, stands on the lane's
        branch and the base (`ws.base_name`) contains its HEAD; otherwise keep both and say why.
        `git branch -d` runs in the worktree that has the base checked out, else in the repo, whose
        HEAD then decides whether git counts the branch as merged."""

        def kept(reason: str) -> LaneRelease:
            return LaneRelease(released=False, reason=reason)

        path = ws.path.resolve()
        branch = self.lane_branch(ws.lane)
        if not (path.exists() and path in self._registered_worktrees()):
            return kept(f"{path} is no registered worktree")
        current = self._out(["symbolic-ref", "-q", "--short", "HEAD"], path)
        if current != branch:
            return kept(f"the worktree is on {current or 'a detached HEAD'}, not on {branch}")
        status = self._run(["status", "--porcelain", "--untracked-files=normal"], path)
        if status.returncode != 0:
            return kept(f"git status failed: {status.stderr.strip()}")
        if status.stdout.strip():
            changed = status.stdout.strip().splitlines()
            more = f" and {len(changed) - 3} more" if len(changed) > 3 else ""
            return kept(f"the worktree has uncommitted changes: {', '.join(changed[:3])}{more}")
        base = ws.base_name or ws.base_ref
        head = self.rev_parse("HEAD", path)
        if not base or not head:
            return kept("the lane's HEAD or base does not resolve")
        contained = self._run(["merge-base", "--is-ancestor", head, base])
        if contained.returncode == 1:
            return kept(f"{base} does not contain the lane's HEAD {head[:12]}")
        if contained.returncode != 0:
            return kept(f"git merge-base --is-ancestor failed: {contained.stderr.strip()}")
        try:
            self._must(["worktree", "remove", str(path)])
        except GitError as exc:
            return kept(str(exc))
        # `git branch -d` checks "merged" against the HEAD of the checkout it runs in: run it where
        # the base is checked out, else in the repo
        deleted = self._run(["branch", "-d", branch], self._checkout_of(base) or self.repo)
        if deleted.returncode != 0:
            return LaneRelease(
                released=True,
                reason=f"removed worktree {path}; kept branch {branch}: {deleted.stderr.strip()}",
            )
        return LaneRelease(released=True, reason=f"removed worktree {path} and branch {branch}, merged into {base}")


def _git_bytes(args: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    """`git args` for reading: it starts no program the git configuration names; output as bytes,
    as a file may hold any."""
    return read_only_git(args, cwd, env=env)


def _read_git(args: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    """The output of `git args` as text, its line breaks as they are.

    Raises:
        GitError: the command failed.
    """
    proc = _git_bytes(args, cwd, env)
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-5:]
        raise GitError(f"git {' '.join(args)} failed: {' | '.join(tail)}")
    return proc.stdout.decode("utf-8", "replace")


def _read_line(args: Sequence[str], cwd: Path) -> str | None:
    """The stripped output of a reading `git args`, None when it fails or says nothing."""
    proc = _git_bytes(args, cwd)
    return (proc.stdout.decode("utf-8", "replace").strip() or None) if proc.returncode == 0 else None


def _read_commit(ref: str, cwd: Path) -> str | None:
    """The commit `ref` names in `cwd`, None when the repository holds none."""
    return _read_line(["rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], cwd)


def _alternate_entry(path: str) -> str:
    """`path` as one entry of `GIT_ALTERNATE_OBJECT_DIRECTORIES`: git splits the list at colons and
    reads a quoted entry as a C string."""
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


_CHECKOUT_KEY = "Dop-Checkout"
"""The trailer of a snapshot's message that holds `_checkout_state` when it was taken."""

_COMMIT_IDENTITY = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)

_IDENTITY = {
    "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "dopflow"),
    "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "dopflow@localhost"),
    "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "dopflow"),
    "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "dopflow@localhost"),
}
