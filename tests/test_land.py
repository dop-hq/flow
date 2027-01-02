"""Landing a lane: the `scheduler.land` flow rebases it onto its base, an agent resolves conflicts,
gate and review run again, and the base checkout fast-forwards onto the lane branch."""

import asyncio
import os
import re
import shlex
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner
from waits import queued, until

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine, build_plan, default_exec_runner
from dopflow.journal import (
    EdgeTakenEvent,
    EventJournal,
    LaneReleaseEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunCompletedEvent,
    SnapshotTakenEvent,
)
from dopflow.plugins import build_workspace_provider
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.scheduler import Scheduler
from dopflow.schema import WorkflowSpec, load_workflow
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]
NO_MARKERS = "! grep -rq '^<<<<<<<' --exclude-dir=.git ."

Agent = Callable[[SessionRequest], Awaitable[str]]


class FakeHarness:
    """Dispatches each session to `agents[<step id>]` by the session name `<step id>-<attempt>`."""

    name = "claude"
    supports_subagents = False

    def __init__(self, agents: dict[str, Agent]) -> None:
        self.agents = agents
        self.calls: list[SessionRequest] = []

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        self.calls.append(req)
        step = req.name.rsplit("-", 1)[0]
        text = await self.agents[step](req) if step in self.agents else "done"
        return SessionResult(ok=True, session_id=f"s-{req.name}", text=text)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env={**os.environ, **(env or {})}
    ).stdout.strip()


def _sh(cwd: Path, cmd: str) -> str:
    return subprocess.run(["sh", "-c", cmd], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    (repo / "README").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _upstream_commit(repo: Path, files: dict[str, str], message: str = "upstream") -> None:
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", *files)
    _git(repo, "commit", "-q", "-m", message)


def _tasks(path: Path, *ids: str) -> FakeTaskProvider:
    items = [{"id": i, "title": i, "status": "ready"} for i in ids]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


def _fenced(payload: dict[str, Any]) -> str:
    import json

    return "```json\n" + json.dumps(payload) + "\n```"


async def _review(req: SessionRequest) -> str:
    return _fenced({"review.findings": [], "review.criteria": []})


async def _commit_message(req: SessionRequest) -> str:
    return _fenced({"commit.message": "Change the README"})


def _dopflow_yaml(
    *, gate: str = NO_MARKERS, base_gate: str | None = None, base_clean_wait: str = "2", **scheduler: Any
) -> WorkflowSpec:
    """dopflow.yaml as shipped, with gates that need no Python project and a yaml board. It keeps
    landed lanes (`release_landed: false`) so a test can read the lane after its run. The commit
    modules run this repo's scripts/commit.sh, which the test repo does not hold. `base-clean` waits
    `base_clean_wait` seconds at most and looks again every 0.1 seconds. It lands on the base checkout:
    the integration branch, its pull request and the pull requests it closes belong to a wave, and so
    does `base-tree`: without it and without `base-gate`'s `when:`, every landing gates the base."""
    data = yaml.safe_load((REPO / "dopflow.yaml").read_text(encoding="utf-8"))
    data["entry"] = "build"
    data["scheduler"].pop("land_branch", None)
    data["flows"]["land"] = [
        s for s in data["flows"]["land"] if s.get("use") not in ("wave-pr-draft", "ci-wait", "wave-pr-ready", "close-prs")
    ]
    data["tasks"] = {**data["tasks"], "provider": "yaml"}
    data["tasks"].pop("options", None)
    data["intake"].pop("labels")  # the test boards hold one project's tasks
    data["modules"]["gate"]["cmd"] = gate
    data["modules"]["base-gate"] = {
        "type": "exec",
        "access": "base-write",
        "lock": "base",
        "cmd": base_gate or f"cd {{{{base.dir}}}} && {gate}",
    }
    data["flows"]["land"].append(
        {
            "use": "base-gate",
            "on_fail": {"call": "repair-base", "then": "base-clean", "max": 2, "park": True},
        }
    )
    clean = data["modules"]["base-clean"]["cmd"]
    assert "wait=60" in clean and "interval=5" in clean
    data["modules"]["base-clean"]["cmd"] = clean.replace("wait=60", f"wait={base_clean_wait}").replace(
        "interval=5", "interval=0.1"
    )
    data["scheduler"] = {**data["scheduler"], "release_landed": False, **scheduler}
    for name in ("commit", "commit-with-message", "reword-last-commit", "land-commit"):
        cmd = data["modules"][name]["cmd"]
        data["modules"][name]["cmd"] = cmd.replace("scripts/commit.sh", str(REPO / "scripts" / "commit.sh"))
    return WorkflowSpec.model_validate(data)


def _engine(
    wf: WorkflowSpec,
    tmp_path: Path,
    tasks: FakeTaskProvider,
    harness: FakeHarness,
    *,
    workspace: Any,
    exec_runner: Any = None,
    land: bool = True,
) -> StepEngine:
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=workspace,
        harness_factory=lambda name: harness,
        exec_runner=exec_runner,
        workflow_dir=REPO,
        land=land,
    )


def _events(outcome: Any) -> list[Any]:
    return EventJournal(outcome.events_path.parent).read_events()


def _ended(events: list[Any]) -> list[tuple[str, bool]]:
    """`(node, ok)` of every node attempt that ended, in order."""
    return [
        (ev.node_id, isinstance(ev, NodeCompletedEvent))
        for ev in events
        if isinstance(ev, NodeCompletedEvent | NodeFailedEvent)
    ]


def _nodes(events: list[Any]) -> list[str]:
    return [ev.node_id for ev in events if isinstance(ev, NodeStartedEvent)]


# ------------------------------------------------------------------ #2 and #6 conflicting rebase


def test_conflicting_rebase_is_resolved_reviewed_again_and_merged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    seen: dict[str, Any] = {}

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "README").write_text("lane\n", encoding="utf-8")
        (req.cwd / "lane.txt").write_text("lane\n", encoding="utf-8")
        # meanwhile the base moves: a conflicting change to README and a file of its own
        _upstream_commit(repo, {"README": "upstream\n", "upstream.txt": "upstream\n"})
        return "done"

    async def resolve(req: SessionRequest) -> str:
        seen["resolve_prompt"] = req.prompt
        assert "<<<<<<<" in (req.cwd / "README").read_text(encoding="utf-8")
        (req.cwd / "README").write_text("upstream\nlane\n", encoding="utf-8")
        _git(req.cwd, "add", "README")
        _git(req.cwd, "rebase", "--continue", env={"GIT_EDITOR": "true"})
        _git(req.cwd, "commit", "-q", "--amend", "-m", "The agent's own message")  # the flow rewrites it
        (req.cwd / "extra.txt").write_text("extra\n", encoding="utf-8")
        _git(req.cwd, "add", "extra.txt")
        _git(req.cwd, "commit", "-q", "-m", "A second lane commit")  # the flow rewrites only the last one's message
        return "resolved README: kept both lines"

    async def review(req: SessionRequest) -> str:
        seen.setdefault("reviews", []).append(req.prompt)
        return await _review(req)

    async def resolve_review(req: SessionRequest) -> str:
        seen.setdefault("reviews", []).append(req.prompt)
        return _fenced({"resolve.findings": []})

    async def lane_message(req: SessionRequest) -> str:
        seen.setdefault("message_prompts", []).append(req.prompt)
        return _fenced({"commit.message": "Change the README, keeping the base's line"})

    harness = FakeHarness(
        {
            "implement": implement,
            "resolve-conflicts": resolve,
            "review": review,
            "resolve-review": resolve_review,
            "commit-message": _commit_message,
            "lane-commit-message": lane_message,
        }
    )
    engine = _engine(_dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo))
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error

    events = _events(outcome)
    ended = _ended(events)
    assert ("land/rebase", False) in ended  # the conflict fails the rebase by its exit code
    calls = [ev for ev in events if isinstance(ev, EdgeTakenEvent)]
    assert [(t.node_id, t.target, t.then) for t in calls] == [("land/rebase", "resolve", "base-clean")]
    after_rebase = ended[ended.index(("land/rebase", False)) + 1 :]
    assert after_rebase == [
        ("resolve/resolve-conflicts", True),
        ("resolve/rebase-check", True),
        ("resolve/gate", True),
        ("resolve/resolve-review", True),
        ("resolve/lane-commit-message", True),
        ("resolve/reword-last-commit", True),
        ("land/base-clean", True),
        ("land/merge", True),
        ("land/base-gate", True),
    ]
    assert "land/gate" not in _nodes(events)  # `then: merge` skips the land flow's gate
    assert "git rebase main" in seen["resolve_prompt"] and "CONFLICT" in seen["resolve_prompt"]
    assert "Leave the lane commit's message alone" in seen["resolve_prompt"]
    assert "git merge-base main HEAD" in seen["message_prompts"][-1]

    lane = repo / ".dopflow" / "worktrees" / "lane-T-1"
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "dop/lane-T-1")
    assert _git(repo, "log", "--format=%s", "main").splitlines() == [
        "Change the README, keeping the base's line",
        "The agent's own message",
        "upstream",
        "base",
    ]
    # the landed message is the one the resolve flow journaled, not the build's or the agent's
    body = _git(repo, "log", "-1", "--format=%B", "main")
    assert body.startswith("Change the README, keeping the base's line\n") and "Dopflow: T-1 | " in body
    assert (repo / "README").read_text(encoding="utf-8") == "upstream\nlane\n"
    assert (repo / "upstream.txt").is_file() and (repo / "lane.txt").is_file()
    assert not Path(_git(lane, "rev-parse", "--absolute-git-dir"), "rebase-merge").exists()
    assert subprocess.run(["git", "grep", "-q", "<<<<<<<"], cwd=lane, check=False).returncode == 1
    assert tasks.get_task("T-1").status == "done"  # dopflow.yaml: a landed run applies `landed`

    # #6: the second review's memory is the snapshot carried onto the new base
    first, second = seen["reviews"]
    refs = re.findall(r"refs/dop/snapshots/[^\"\s\]]+", second)
    assert len(refs) == 2 and not re.findall(r"refs/dop/snapshots/", first)
    old, carried = refs
    snaps = [ev for ev in events if isinstance(ev, SnapshotTakenEvent)]
    # carried once the rebase replayed the lane's commit onto the new base
    assert [(s.node_id, s.module) for s in snaps] == [
        ("build/review", "review"),
        ("resolve/resolve-conflicts", "review"),
    ]
    # against the snapshot before the rebase, the base's own change would show as the lane's
    assert "upstream.txt" in _git(lane, "diff", "--name-only", old, "HEAD").splitlines()
    # against the carried one, only the lane's change since the last review: the resolution
    assert _git(lane, "diff", "--name-only", carried, "HEAD").splitlines() == ["README", "extra.txt"]


def _conflicting_lane(repo: Path, resolve_reviews: list[list[dict[str, Any]]]) -> tuple[FakeHarness, dict[str, Any]]:
    """Agents for a lane whose README conflicts with the base. The resolve agent first keeps only
    the lane's side; the reviews after it return `resolve_reviews` in turn (the last one repeats),
    and a resumed resolve agent fixes the lane by keeping both sides."""
    seen: dict[str, Any] = {"resolve": [], "reviews": 0}

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "README").write_text("lane\n", encoding="utf-8")
        _upstream_commit(repo, {"README": "upstream\n"})
        return "done"

    async def resolve(req: SessionRequest) -> str:
        seen["resolve"].append(req)
        if Path(_git(req.cwd, "rev-parse", "--absolute-git-dir"), "rebase-merge").exists():
            (req.cwd / "README").write_text("lane\n", encoding="utf-8")  # drops the base's side
            _git(req.cwd, "add", "README")
            _git(req.cwd, "rebase", "--continue", env={"GIT_EDITOR": "true"})
        else:
            (req.cwd / "README").write_text("upstream\nlane\n", encoding="utf-8")
            _git(req.cwd, "commit", "-q", "--amend", "--no-edit", "-a")
        return "resolved"

    async def resolve_review(req: SessionRequest) -> str:
        findings = resolve_reviews[min(seen["reviews"], len(resolve_reviews) - 1)]
        seen["reviews"] += 1
        return _fenced({"resolve.findings": findings})

    harness = FakeHarness(
        {
            "implement": implement,
            "resolve-conflicts": resolve,
            "review": _review,
            "resolve-review": resolve_review,
            "commit-message": _commit_message,
            "lane-commit-message": _commit_message,
        }
    )
    return harness, seen


DROPPED = {"file": "README", "line": 1, "severity": "high", "body": "the base's line is gone"}


def test_a_finding_of_the_review_after_resolving_sends_the_lane_back_before_it_lands(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    harness, seen = _conflicting_lane(repo, [[DROPPED], []])
    outcome = asyncio.run(
        _engine(_dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo)).run(only_task="T-1")
    )
    assert outcome.ok, outcome.error
    events = _events(outcome)
    taken = [(t.node_id, t.edge, t.target) for t in events if isinstance(t, EdgeTakenEvent)]
    assert ("resolve/resolve-review", "on_findings", "resolve-conflicts") in taken
    _, again = seen["resolve"]
    assert again.resume_session_id == "s-resolve-conflicts-1"  # the same session fixes its resolution
    assert "the base's line is gone" in again.prompt
    assert (repo / "README").read_text(encoding="utf-8") == "upstream\nlane\n"
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "dop/lane-T-1")


def test_a_resolution_the_review_keeps_rejecting_never_lands(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    harness, _ = _conflicting_lane(repo, [[DROPPED]])
    outcome = asyncio.run(
        _engine(_dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo)).run(only_task="T-1")
    )
    assert not outcome.ok and "exhausted" in (outcome.error or "")
    assert "land/merge" not in _nodes(_events(outcome))
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["upstream", "base"]  # not landed
    task = tasks.get_task("T-1")
    assert task.status == "blocked" and any("the base's line is gone" in c for c in task.meta.get("comments", []))


def test_rebase_check_fails_on_conflict_markers_only(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    check = load_workflow(REPO / "dopflow.yaml").modules["rebase-check"].cmd
    assert check is not None
    cmd = check.replace("{{base.ref}}", "main")

    def run_check() -> int:
        return subprocess.run(["sh", "-c", cmd], cwd=repo, check=False, capture_output=True).returncode

    _git(repo, "checkout", "-q", "-b", "lane")
    _upstream_commit(repo, {"notes.md": "a line break  \nnext\n", "tabs.txt": " \tindented\n"}, "whitespace")
    assert run_check() == 0  # whitespace is no conflict
    _upstream_commit(repo, {"README": "<<<<<<< HEAD\nbase\n=======\nlane\n>>>>>>> 1234abc (lane)\n"}, "markers")
    assert run_check() != 0


def test_snapshot_is_not_carried_when_the_base_did_not_move(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "lane.txt").write_text("lane\n", encoding="utf-8")
        return "done"

    harness = FakeHarness({"implement": implement, "review": _review, "commit-message": _commit_message})
    outcome = asyncio.run(
        _engine(_dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo)).run(only_task="T-1")
    )
    assert outcome.ok, outcome.error
    events = _events(outcome)
    assert [s.node_id for s in events if isinstance(s, SnapshotTakenEvent)] == ["build/review"]
    assert [n for n, _ in _ended(events) if n.startswith("land/")] == [
        "land/rebase",
        "land/base-clean",
        "land/merge",
        "land/base-gate",
    ]
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "dop/lane-T-1")


# ------------------------------------------------------------------ the journal records the heads


def test_a_node_that_moves_head_journals_it_and_the_merge_journals_the_base_head(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "lane.txt").write_text("lane\n", encoding="utf-8")
        _upstream_commit(repo, {"upstream.txt": "upstream\n"})  # the base moves: the rebase moves the lane
        return "done"

    harness = FakeHarness({"implement": implement, "review": _review, "commit-message": _commit_message})
    outcome = asyncio.run(
        _engine(_dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo)).run(only_task="T-1")
    )
    assert outcome.ok, outcome.error
    done = {ev.node_id: ev for ev in _events(outcome) if isinstance(ev, NodeCompletedEvent)}
    lane = tmp_path / "repo" / ".dopflow" / "worktrees" / "lane-T-1"
    committed = done["build/commit-with-message"].head
    assert committed is not None and _git(lane, "log", "-1", "--format=%s", committed) == "Change the README"
    assert done["land/rebase"].head == _git(repo, "rev-parse", "dop/lane-T-1") != committed
    assert done["land/merge"].base_head == _git(repo, "rev-parse", "main") == done["land/rebase"].head
    # nodes that left HEAD where it was journal no head; only the base-write node reads the base
    assert done["build/implement"].head is None and done["land/gate"].head is None
    assert done["land/merge"].head is None
    assert all(ev.base_head is None for nid, ev in done.items() if nid != "land/merge")


class _FileHeadProvider(FakeWorkspaceProvider):
    """A workspace whose HEAD is the content of its file `HEAD`: shows the engine reads HEAD through
    `WorkspaceProvider.head` only."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, shared=False)
        self.reads: list[Path] = []

    def head(self, ws: Any) -> str | None:
        self.reads.append(ws.path)
        f = ws.path / "HEAD"
        return f.read_text(encoding="utf-8").strip() if f.exists() else None


def test_heads_are_read_through_the_workspace_provider(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    wf = WorkflowSpec.model_validate(
        {
            "name": "heads",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land"},
            "modules": {
                "write": {"type": "agent", "requires": "llm", "prompt": "write"},
                "stay": {"type": "exec", "cmd": "true"},
                "commit": {"type": "exec", "cmd": "echo lane-1 > HEAD"},
                "merge": {"type": "exec", "access": "base-write", "cmd": "echo base-1 > {{base.dir}}/HEAD"},
            },
            "flows": {
                "build": [{"use": "write"}, {"use": "stay"}, {"use": "commit"}],
                "land": [{"use": "merge"}],
            },
        }
    )

    async def write(req: SessionRequest) -> str:
        (req.cwd / "HEAD").write_text("lane-0\n", encoding="utf-8")
        return "done"

    workspace = _FileHeadProvider(tmp_path / "lanes")
    harness = FakeHarness({"write": write})
    outcome = asyncio.run(_engine(wf, tmp_path, tasks, harness, workspace=workspace).run(only_task="T-1"))
    assert outcome.ok, outcome.error
    done = {ev.node_id: ev for ev in _events(outcome) if isinstance(ev, NodeCompletedEvent)}
    assert [(n, e.head, e.base_head) for n, e in done.items()] == [
        ("build/write", "lane-0", None),
        ("build/stay", None, None),
        ("build/commit", "lane-1", None),
        ("land/merge", None, "base-1"),
    ]
    assert workspace.root in workspace.reads  # the base checkout's HEAD, read through the provider


# ------------------------------------------------------------------ a rebase a resume repeats


class _Died(BaseException):
    """Stands for dop dying once a command ended and before the journal holds its end."""


@pytest.mark.parametrize("base_moves", [True, False], ids=["base-moved", "base-unmoved"])
def test_a_rebase_repeated_after_a_crash_still_reports_that_it_moved_the_lane(
    tmp_path: Path, base_moves: bool
) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    died: list[str] = []

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "lane.txt").write_text("lane\n", encoding="utf-8")
        if base_moves:
            _upstream_commit(repo, {"upstream.txt": "upstream\n"})
        return "done"

    async def dies_after_the_rebase(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        result = await default_exec_runner(cmd, cwd, env, **kwargs)
        if "git rebase" in cmd and "rebase.moved" in cmd and not died:
            died.append(cmd)
            raise _Died
        return result

    harness = FakeHarness({"implement": implement, "review": _review, "commit-message": _commit_message})

    def run() -> Any:
        engine = _engine(
            _dopflow_yaml(),
            tmp_path,
            tasks,
            harness,
            workspace=build_workspace_provider(repo),
            exec_runner=dies_after_the_rebase,
        )
        return asyncio.run(engine.run(only_task="T-1"))

    with pytest.raises(_Died):
        run()
    outcome = run()

    assert outcome.ok and outcome.resumed, outcome.error
    events = _events(outcome)
    (rebased,) = [e for e in events if isinstance(e, NodeCompletedEvent) and e.node_id == "land/rebase"]
    assert rebased.outputs == {"rebase.moved": base_moves}
    assert ("land/gate" in _nodes(events)) is base_moves


# ------------------------------------------------------------------ #3 the base moves before the merge


def test_merge_that_cannot_fast_forward_goes_back_to_rebase(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    moved = {"done": False}

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if "merge --ff-only" in cmd and not moved["done"]:
            moved["done"] = True  # another lane landed between this lane's rebase and its merge
            _upstream_commit(repo, {"other.txt": "other\n"}, "other lane")
        return await default_exec_runner(cmd, cwd, env)

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "lane.txt").write_text("lane\n", encoding="utf-8")
        return "done"

    harness = FakeHarness({"implement": implement, "review": _review, "commit-message": _commit_message})
    engine = _engine(
        _dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo), exec_runner=exec_runner
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    events = _events(outcome)
    assert [n for n in _ended(events) if n[0].startswith("land/")] == [
        ("land/rebase", True),
        ("land/base-clean", True),
        ("land/merge", False),
        ("land/rebase", True),
        ("land/gate", True),
        ("land/base-clean", True),
        ("land/merge", True),
        ("land/base-gate", True),
    ]
    taken = [(t.node_id, t.target, t.count) for t in events if isinstance(t, EdgeTakenEvent)]
    assert taken == [("land/merge", "rebase", 1)]
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["Change the README", "other lane", "base"]


@pytest.mark.parametrize(("module_lock", "step_lock", "peak"), [("base", None, 1), (None, "base", 1), (None, None, 3)])
def test_a_locked_step_never_runs_in_two_lanes_at_once(
    tmp_path: Path, module_lock: str | None, step_lock: str | None, peak: int
) -> None:
    state = {"active": 0, "peak": 0, "merged": []}

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd.startswith("merge"):
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            # every lane stands at the lock before one leaves it, so a lock that admits more shows
            await until(
                lambda: state["active"] + len(state["merged"]) + sum(map(queued, engine._locks.values())) >= 3,
                "all three lanes at the merge",
            )
            state["active"] -= 1
            state["merged"].append(env["DOP_LANE"])
        return ExecResult(0)

    merge: dict[str, Any] = {"type": "exec", "access": "base-write", "cmd": "merge {{lane.branch}}"}
    if module_lock:
        merge["lock"] = module_lock
    step: dict[str, Any] = {"use": "merge", **({"lock": step_lock} if step_lock else {})}
    wf = WorkflowSpec.model_validate(
        {
            "name": "lock-demo",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land", "concurrency": 3},
            "modules": {"work": {"type": "exec", "cmd": "work"}, "merge": merge},
            "flows": {
                "build": [{"use": "work"}],
                "land": [step],
            },
        }
    )
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2", "T-3")
    engine = _engine(
        wf,
        tmp_path,
        tasks,
        FakeHarness({}),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(Scheduler(engine, tasks=tasks).run())
    assert outcome.ok
    assert sorted(state["merged"]) == ["lane-T-1", "lane-T-2", "lane-T-3"]  # the scheduler lands too
    assert state["peak"] == peak


# ------------------------------------------------------------------ the base checkout holds uncommitted edits


async def _lane_edits_readme_and_adds_new(req: SessionRequest) -> str:
    (req.cwd / "README").write_text("lane\n", encoding="utf-8")
    (req.cwd / "new.txt").write_text("lane\n", encoding="utf-8")
    return "done"


def _watched_sleep(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A `sleep` command that leaves a file behind, and the `PATH` that finds it: a command that
    waits in a loop shows the file once it found what it waits for still missing."""
    sleeping, bin_dir = tmp_path / "sleeping", tmp_path / "sleep-bin"
    bin_dir.mkdir()
    stub = bin_dir / "sleep"
    stub.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(sleeping))}\nexec /bin/sleep 0.1\n", encoding="utf-8")
    stub.chmod(0o755)
    return sleeping, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.parametrize(
    "clean",
    [
        pytest.param(lambda repo: _git(repo, "stash", "push", "-q", "-m", "operator"), id="stashed"),
        pytest.param(lambda repo: _git(repo, "checkout", "--", "README"), id="reset"),
    ],
)
def test_base_clean_waits_for_an_uncommitted_edit_to_a_lane_file_then_merges(
    tmp_path: Path, clean: Callable[[Path], None]
) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    (repo / "README").write_text("operator's edit\n", encoding="utf-8")  # uncommitted, in the base checkout
    waited: dict[str, Any] = {}
    sleeping, stubs = _watched_sleep(tmp_path)

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if "base-clean" in cmd:
            async def clean_later() -> None:
                await until(sleeping.exists, "base-clean to wait for the base")
                waited["dirty"] = _git(repo, "status", "--porcelain")
                clean(repo)

            later = asyncio.create_task(clean_later())
            result = await default_exec_runner(cmd, cwd, {**env, **stubs})
            await later
            return result
        return await default_exec_runner(cmd, cwd, env)

    harness = FakeHarness(
        {"implement": _lane_edits_readme_and_adds_new, "review": _review, "commit-message": _commit_message}
    )
    engine = _engine(
        _dopflow_yaml(base_clean_wait="30"),
        tmp_path,
        tasks,
        harness,
        workspace=build_workspace_provider(repo),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    assert waited["dirty"] == "M README"  # base-clean still waited when the base was cleaned
    events = _events(outcome)
    assert [n for n in _ended(events) if n[0].startswith("land/")] == [
        ("land/rebase", True),
        ("land/base-clean", True),
        ("land/merge", True),
        ("land/base-gate", True),
    ]
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "dop/lane-T-1")
    assert (repo / "README").read_text(encoding="utf-8") == "lane\n"


def test_base_clean_passes_once_the_edit_is_committed_and_the_moved_base_goes_back_to_rebase(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    # the operator's edit matches the lane's, so the rebase onto the commit has no conflict
    (repo / "README").write_text("lane\n", encoding="utf-8")
    cleaned = {"done": False}
    sleeping, stubs = _watched_sleep(tmp_path)

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if "base-clean" in cmd and not cleaned["done"]:
            cleaned["done"] = True

            async def commit_later() -> None:
                await until(sleeping.exists, "base-clean to wait for the base")
                _git(repo, "commit", "-q", "-am", "operator")

            later = asyncio.create_task(commit_later())
            result = await default_exec_runner(cmd, cwd, {**env, **stubs})
            await later
            return result
        return await default_exec_runner(cmd, cwd, env)

    harness = FakeHarness(
        {"implement": _lane_edits_readme_and_adds_new, "review": _review, "commit-message": _commit_message}
    )
    engine = _engine(
        _dopflow_yaml(base_clean_wait="30"),
        tmp_path,
        tasks,
        harness,
        workspace=build_workspace_provider(repo),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    assert [n for n in _ended(_events(outcome)) if n[0].startswith("land/")] == [
        ("land/rebase", True),
        ("land/base-clean", True),  # the commit cleaned the base
        ("land/merge", False),  # and moved it: the merge cannot fast-forward
        ("land/rebase", True),
        ("land/gate", True),
        ("land/base-clean", True),
        ("land/merge", True),
        ("land/base-gate", True),
    ]
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["Change the README", "operator", "base"]
    assert (repo / "new.txt").is_file()


def test_base_clean_fails_when_it_cannot_read_the_base_checkout(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "lane")
    _upstream_commit(repo, {"README": "lane\n"}, "lane")
    gone = tmp_path / "not-a-checkout"
    gone.mkdir()
    check = _dopflow_yaml().modules["base-clean"].cmd
    assert check is not None
    cmd = check.replace("{{base.ref}}", "main").replace("{{lane.branch}}", "lane").replace("{{base.dir}}", str(gone))
    res = subprocess.run(
        ["sh", "-c", cmd], cwd=repo, check=False, capture_output=True, text=True,
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path)},
    )
    assert res.returncode != 0 and "cannot read the base checkout" in res.stderr


@pytest.mark.parametrize(
    ("dirty", "named"),
    [
        ({"README": "operator's edit\n"}, "README"),  # an uncommitted edit to a file the lane changes
        ({"new.txt": "operator's file\n"}, "new.txt"),  # an untracked file where the lane adds one
    ],
)
def test_base_clean_that_times_out_parks_the_run_at_base_clean_naming_the_dirty_files(
    tmp_path: Path, dirty: dict[str, str], named: str
) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    for name, text in dirty.items():
        (repo / name).write_text(text, encoding="utf-8")
    (repo / "unrelated.txt").write_text("not the lane's\n", encoding="utf-8")  # does not block the merge
    harness = FakeHarness(
        {"implement": _lane_edits_readme_and_adds_new, "review": _review, "commit-message": _commit_message}
    )
    engine = _engine(_dopflow_yaml(base_clean_wait="1"), tmp_path, tasks, harness, workspace=build_workspace_provider(repo))
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert not outcome.ok and outcome.parked
    events = _events(outcome)
    assert "land/merge" not in _nodes(events)
    assert not [ev for ev in events if isinstance(ev, NodeFailedEvent)]
    waits = [ev for ev in events if ev.event == "node_waiting"]
    assert [ev.node_id for ev in waits] == ["land/base-clean"]
    log = (outcome.events_path.parent / "logs" / "land_base-clean-1.log").read_text(encoding="utf-8")
    assert named in log and "unrelated.txt" not in log
    assert named in waits[0].reason
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["base"]  # not landed
    assert (repo / named).read_text(encoding="utf-8") == dirty[named]  # the operator's work stays


def test_base_clean_passes_when_the_lane_changes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "README").write_text("operator's edit\n", encoding="utf-8")
    check = _dopflow_yaml().modules["base-clean"].cmd
    assert check is not None
    _git(repo, "branch", "lane")
    cmd = check.replace("{{base.ref}}", "main").replace("{{lane.branch}}", "lane").replace("{{base.dir}}", str(repo))
    assert subprocess.run(["sh", "-c", cmd], cwd=repo, check=False, capture_output=True).returncode == 0


# ------------------------------------------------------------------ the base checkout's gate after the merge


def test_dopflow_yaml_gates_the_base_checkout_after_the_merge_without_writing_a_cache() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    draft = wf.modules["wave-pr-draft"]
    assert draft.type == "exec" and draft.access == "lane-push" and draft.lock == "base"
    ci_wait = wf.modules["ci-wait"]
    assert ci_wait.type == "exec" and ci_wait.access == "lane-push" and ci_wait.lock is None
    ready = wf.modules["wave-pr-ready"]
    assert ready.type == "exec" and ready.access == "lane-push" and ready.lock is None
    step = next(s for s in wf.flows["land"] if s.use == "ci-wait")
    assert step.on_fail is not None
    assert (step.on_fail.call, step.on_fail.then, step.on_fail.max) == ("repair-base", "base-clean", 2)
    assert step.on_fail.park
    assert [s.use for s in wf.flows["repair-base"]] == [
        "repair",
        "repair-changed",
        "gate",
        "repair-review",
        "land-commit-message",
        "land-commit",
    ]
    repair = wf.modules["repair"]
    assert repair.type == "agent" and repair.access == "worktree-write"
    prompt = (REPO / (repair.prompt or "")).read_text(encoding="utf-8")
    assert "{{failure.quoted}}" in prompt and "{{repair.findings}}" in prompt
    # the repair's review sees only the repair and leaves the build review's criteria alone
    repair_review = wf.modules["repair-review"]
    assert repair_review.access == "read-only" and repair_review.outputs == ["repair.findings"]
    review_prompt = (REPO / (repair_review.prompt or "")).read_text(encoding="utf-8")
    assert "review.criteria" not in review_prompt and "land_base-gate-" in review_prompt


class _CheckingTasks(FakeTaskProvider):
    """A fake board that records which criteria the engine checks."""

    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        super().__init__(tasks)
        self.checked: list[tuple[list[int], list[int]]] = []

    def check_criteria(self, task_id: str, ac: list[int], dod: list[int]) -> None:
        self.checked.append((list(ac), list(dod)))


def test_a_red_base_is_repaired_in_the_lane_merged_again_and_gated_again(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _CheckingTasks([{"id": "T-1", "title": "T-1", "status": "ready", "criteria": ["one", "two"]}])
    seen: dict[str, Any] = {}

    async def implement(req: SessionRequest) -> str:
        # passes the lane's gate, fails the base checkout's gate
        (req.cwd / "broken.txt").write_text("only the base checkout trips on this\n", encoding="utf-8")
        return "done"

    async def repair(req: SessionRequest) -> str:
        seen["repair"] = req
        assert _git(req.cwd, "rev-parse", "HEAD") == _git(repo, "rev-parse", "main")  # the lane is the base
        (req.cwd / "broken.txt").unlink()
        return "removed broken.txt"

    async def commit_message(req: SessionRequest) -> str:
        n = seen["messages"] = seen.get("messages", 0) + 1
        return _fenced({"commit.message": "Change the README" if n == 1 else "Repair the base"})

    async def review(req: SessionRequest) -> str:
        # only the build review vouches for the task; a later review of a repair would not
        met = req.log_path is not None and req.log_path.name.startswith("build")
        criteria = [{"kind": "ac", "index": i, "met": met, "evidence": "test"} for i in (1, 2)]
        return _fenced({"review.findings": [], "review.criteria": criteria})

    async def repair_review(req: SessionRequest) -> str:
        seen["repair_review"] = req
        return _fenced({"repair.findings": []})

    harness = FakeHarness(
        {
            "implement": implement,
            "repair": repair,
            "review": review,
            "repair-review": repair_review,
            "commit-message": commit_message,
            "land-commit-message": commit_message,
        }
    )
    wf = _dopflow_yaml(base_gate="cd {{base.dir}} && ! test -e broken.txt")
    outcome = asyncio.run(_engine(wf, tmp_path, tasks, harness, workspace=build_workspace_provider(repo)).run(only_task="T-1"))
    assert outcome.ok, outcome.error

    events = _events(outcome)
    land = [n for n in _ended(events) if not n[0].startswith("build/")]
    assert land == [
        ("land/rebase", True),
        ("land/base-clean", True),
        ("land/merge", True),
        ("land/base-gate", False),
        ("repair-base/repair", True),
        ("repair-base/repair-changed", True),
        ("repair-base/gate", True),
        ("repair-base/repair-review", True),
        ("repair-base/land-commit-message", True),
        ("repair-base/land-commit", True),
        ("land/base-clean", True),
        ("land/merge", True),
        ("land/base-gate", True),
    ]
    taken = [(t.node_id, t.target, t.then, t.count) for t in events if isinstance(t, EdgeTakenEvent)]
    assert taken == [("land/base-gate", "repair-base", "base-clean", 1)]
    assert "`land/base-gate`" in seen["repair"].prompt  # the base gate's failure reaches the agent
    assert seen["repair"].cwd != repo  # the agent works in the lane, not the base checkout
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "dop/lane-T-1")
    assert _git(repo, "log", "--format=%s", "main").splitlines() == ["Repair the base", "Change the README", "base"]
    assert not (repo / "broken.txt").exists()
    assert tasks.get_task("T-1").status == "done"
    assert seen["repair_review"].prompt.count("land/base-gate") >= 1
    assert tasks.checked == [([1, 2], [])]  # the build review's criteria, not the repair review's


def test_a_base_repair_that_runs_out_parks_the_run_at_base_gate_and_resume_reruns_it(tmp_path: Path) -> None:
    calls: list[str] = []
    base_is_red = True

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if "git rebase" in cmd:
            return ExecResult(0, stdout=_fenced({"rebase.moved": False}))
        if cmd.startswith("cd ") and base_is_red:
            return ExecResult(1, stderr="test_paths FAILED: only in the base checkout")
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")

    async def repair_review(req: SessionRequest) -> str:
        return _fenced({"repair.findings": []})

    harness = FakeHarness(
        {
            "review": _review,
            "repair-review": repair_review,
            "commit-message": _commit_message,
            "land-commit-message": _commit_message,
        }
    )
    engine = _engine(
        _dopflow_yaml(),
        tmp_path,
        tasks,
        harness,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.parked and not outcome.ok
    assert "on_fail max=2 exhausted" in (outcome.error or "")
    events = _events(outcome)
    assert _nodes(events).count("repair-base/repair") == 2
    assert [n for n in _ended(events) if n[0] in ("land/merge", "land/base-gate")] == [
        ("land/merge", True),
        ("land/base-gate", False),
    ] * 3
    assert not [ev for ev in events if isinstance(ev, RunCompletedEvent)]
    assert [(ev.node_id, ev.parks_step) for ev in events if isinstance(ev, NodeWaitingEvent)] == [
        ("land/base-gate", True)
    ]
    assert tasks.get_task("T-1").status == "in_progress"

    # still red: the resume re-runs base-gate only, and parks again without a repair round left
    again = asyncio.run(engine.run(only_task="T-1"))
    assert again.parked
    events = _events(again)
    assert _nodes(events).count("repair-base/repair") == 2
    assert _nodes(events).count("land/base-gate") == 4

    base_is_red = False
    done = asyncio.run(engine.run(only_task="T-1"))
    assert done.ok, done.error
    events = _events(done)
    assert _nodes(events).count("land/base-gate") == 5
    assert _nodes(events).count("land/merge") == 3
    assert tasks.get_task("T-1").status == "done"


# ------------------------------------------------------------------ a lane red after a clean rebase


def test_dopflow_yaml_repairs_a_lane_whose_gate_fails_after_a_clean_rebase() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    step = next(s for s in wf.flows["land"] if s.use == "gate")
    assert step.on_fail is not None
    assert (step.on_fail.call, step.on_fail.then, step.on_fail.max) == ("repair-lane", "base-clean", 2)
    assert [s.use for s in wf.flows["repair-lane"]] == [
        "lane-repair",
        "gate",
        "lane-repair-review",
        "land-commit-message",
        "land-commit",
    ]
    repair = wf.modules["lane-repair"]
    assert repair.type == "agent" and repair.access == "worktree-write"
    assert repair.requires == "llm(task:standard)"
    prompt = (REPO / (repair.prompt or "")).read_text(encoding="utf-8")
    for part in ("{{failure.node}}", "{{failure.quoted}}"):
        assert part in prompt
    assert "without a textual conflict" in prompt
    assert "git log $(git merge-base {{lane.branch}}@{1} {{base.ref}})..{{base.ref}}" in prompt
    assert "{{lane-repair.findings}}" in prompt
    review = wf.modules["lane-repair-review"]
    assert review.access == "read-only" and review.outputs == ["lane-repair.findings"]
    review_prompt = (REPO / (review.prompt or "")).read_text(encoding="utf-8")
    assert "review.criteria" not in review_prompt and "land_gate-" in review_prompt
    assert "repair-lane" in (REPO / "docs" / "reference" / "scheduler.md").read_text(encoding="utf-8")


# a gate that passes while every file `uses.txt` names exists
_USES_GATE = 'test ! -e uses.txt || test -e "$(cat uses.txt)"'


def test_a_lane_red_after_a_clean_rebase_is_repaired_in_the_lane_and_lands(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _upstream_commit(repo, {"old.txt": "module\n"}, "add old.txt")
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    seen: dict[str, Any] = {}

    async def implement(req: SessionRequest) -> str:
        # the lane renames old.txt; meanwhile the base adds a user of old.txt: no textual conflict
        (req.cwd / "old.txt").unlink()
        (req.cwd / "new.txt").write_text("module\n", encoding="utf-8")
        _upstream_commit(repo, {"uses.txt": "old.txt"}, "use old.txt")
        return "renamed old.txt"

    async def repair(req: SessionRequest) -> str:
        seen["repair"] = req
        # the command the prompt names lists the commits the rebase brought in
        cmd = re.search(r"`(git log \$\(git merge-base [^`]+)`", req.prompt)
        assert cmd is not None
        listed = _sh(req.cwd, cmd.group(1) + " --format=%s").split()
        seen["listed"] = listed
        (req.cwd / "uses.txt").write_text("new.txt", encoding="utf-8")
        return "uses.txt names new.txt"

    async def commit_message(req: SessionRequest) -> str:
        n = seen["messages"] = seen.get("messages", 0) + 1
        return _fenced({"commit.message": "Rename old.txt" if n == 1 else "Repair the lane"})

    async def repair_review(req: SessionRequest) -> str:
        seen["review"] = req
        return _fenced({"lane-repair.findings": []})

    harness = FakeHarness(
        {
            "implement": implement,
            "lane-repair": repair,
            "review": _review,
            "lane-repair-review": repair_review,
            "commit-message": commit_message,
            "land-commit-message": commit_message,
        }
    )
    wf = _dopflow_yaml(gate=_USES_GATE)
    outcome = asyncio.run(_engine(wf, tmp_path, tasks, harness, workspace=build_workspace_provider(repo)).run(only_task="T-1"))
    assert outcome.ok, outcome.error

    events = _events(outcome)
    assert [n for n in _ended(events) if not n[0].startswith("build/")] == [
        ("land/rebase", True),
        ("land/gate", False),
        ("repair-lane/lane-repair", True),
        ("repair-lane/gate", True),
        ("repair-lane/lane-repair-review", True),
        ("repair-lane/land-commit-message", True),
        ("repair-lane/land-commit", True),
        ("land/base-clean", True),
        ("land/merge", True),
        ("land/base-gate", True),
    ]
    taken = [(t.node_id, t.target, t.then, t.count) for t in events if isinstance(t, EdgeTakenEvent)]
    assert taken == [("land/gate", "repair-lane", "base-clean", 1)]
    assert "`land/gate`" in seen["repair"].prompt  # the gate's failure reaches the agent
    assert seen["repair"].cwd != repo
    assert seen["listed"] == ["use", "old.txt"]  # only the base commit the rebase brought in
    assert "land/gate" in seen["review"].prompt
    assert _git(repo, "rev-parse", "main") == _git(repo, "rev-parse", "dop/lane-T-1")
    assert _git(repo, "log", "--format=%s", "main").splitlines() == [
        "Repair the lane",
        "Rename old.txt",
        "use old.txt",
        "add old.txt",
        "base",
    ]
    assert (repo / "uses.txt").read_text(encoding="utf-8") == "new.txt"
    assert tasks.get_task("T-1").status == "done"


def test_a_lane_repair_that_runs_out_fails_the_run_and_blocks_the_task(tmp_path: Path) -> None:
    gates = {"n": 0}

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if "git rebase" in cmd:
            return ExecResult(0, stdout=_fenced({"rebase.moved": True}))
        if cmd == NO_MARKERS:
            gates["n"] += 1
            if gates["n"] > 1:  # the build's gate passes, every gate after the rebase fails
                return ExecResult(1, stderr="ModuleNotFoundError: only after the rebase")
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    harness = FakeHarness({"review": _review, "commit-message": _commit_message})
    engine = _engine(
        _dopflow_yaml(),
        tmp_path,
        tasks,
        harness,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert not outcome.ok
    assert "on_fail max=2 exhausted" in (outcome.error or "")
    events = _events(outcome)
    assert "land/merge" not in _nodes(events)
    assert _nodes(events).count("repair-lane/lane-repair") == 3  # the first round and two resumed ones
    task = tasks.get_task("T-1")
    assert task.status == "blocked"
    assert any("ran out of attempts" in c for c in task.meta.get("comments", []))
    assert any("only after the rebase" in c for c in task.meta.get("comments", []))


# ------------------------------------------------------------------ #4 bounded land loops


@pytest.mark.parametrize(
    ("always_fails", "node", "bound"),
    [
        (("git rebase", "merge --ff-only"), "land/rebase", 2),  # resolved each time, the base keeps moving
        (("git rebase", "rebase-merge"), "resolve/rebase-check", 2),  # the agent leaves the rebase open
        (("merge --ff-only",), "land/merge", 3),
    ],
)
def test_a_land_loop_that_runs_out_applies_the_exhausted_transition(
    tmp_path: Path, always_fails: tuple[str, ...], node: str, bound: int
) -> None:
    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if any(part in cmd for part in always_fails):
            return ExecResult(1, stderr=f"{cmd}: no")
        if "git rebase" in cmd:
            return ExecResult(0, stdout=_fenced({"rebase.moved": False}))
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    async def _resolve_review(req: SessionRequest) -> str:
        return _fenced({"resolve.findings": []})

    harness = FakeHarness(
        {
            "review": _review,
            "resolve-review": _resolve_review,
            "commit-message": _commit_message,
            "lane-commit-message": _commit_message,
        }
    )
    engine = _engine(
        _dopflow_yaml(),
        tmp_path,
        tasks,
        harness,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert not outcome.ok
    assert f"on_fail max={bound} exhausted" in (outcome.error or "")
    task = tasks.get_task("T-1")
    assert task.status == "blocked"  # dopflow.yaml's exhausted transition
    assert any("ran out of attempts" in c for c in task.meta.get("comments", []))
    taken = [(t.node_id, t.count) for t in _events(outcome) if isinstance(t, EdgeTakenEvent)]
    assert max(c for n, c in taken if n == node) == bound


# ------------------------------------------------------------------ #1 configuration


@pytest.mark.parametrize(
    ("edge", "kind", "message"),
    [
        ({"goto": "work", "park": True}, "on_fail", "park needs 'call'"),
        ({"call": "merge", "park": True}, "on_findings", "does not take park"),
    ],
)
def test_park_belongs_to_an_on_fail_call_edge(edge: dict[str, Any], kind: str, message: str) -> None:
    data = _exec_workflow().model_dump(exclude_unset=True, by_alias=True)
    data["flows"]["build"] = [{"use": "work", kind: {"max": 1, **edge}}]
    with pytest.raises(ValidationError, match=message):
        WorkflowSpec.model_validate(data)


def _exec_workflow(*, land: bool = True) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "land-demo",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land"} if land else {},
            "modules": {"work": {"type": "exec", "cmd": "true"}, "merge": {"type": "exec", "cmd": "true"}},
            "flows": {"build": [{"use": "work"}], "land": [{"use": "merge"}]},
        }
    )


@pytest.mark.parametrize(("land_configured", "no_land", "lands"), [(True, False, True), (True, True, False), (False, False, False)])
def test_only_run_lands_after_the_entry_unless_told_not_to(
    tmp_path: Path, land_configured: bool, no_land: bool, lands: bool
) -> None:
    async def ok(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    engine = _engine(
        _exec_workflow(land=land_configured),
        tmp_path,
        tasks,
        FakeHarness({}),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=ok,
        land=not no_land,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok
    assert _nodes(_events(outcome)) == ["build/work", *(["land/merge"] if lands else [])]
    assert tasks.get_task("T-1").status == "in_review"


def test_land_does_not_run_when_the_entry_fails(tmp_path: Path) -> None:
    async def fail_work(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(1, stderr="work failed")

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    engine = _engine(
        _exec_workflow(),
        tmp_path,
        tasks,
        FakeHarness({}),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=fail_work,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert not outcome.ok and _nodes(_events(outcome)) == ["build/work"]


def test_scheduler_merge_is_gone_and_validate_names_scheduler_land(tmp_path: Path) -> None:
    data = _exec_workflow().model_dump(mode="json", exclude_none=True)
    data["scheduler"] = {"merge": "ff-only"}
    with pytest.raises(ValidationError, match="scheduler.land"):
        WorkflowSpec.model_validate(data)
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf_file)], env={"COLUMNS": "300"})
    assert res.exit_code == 1 and "scheduler.land" in res.output


def test_land_must_name_a_flow_other_than_the_entry() -> None:
    data = _exec_workflow().model_dump(mode="json", exclude_none=True)
    for land, msg in (("nope", "not found"), ("build", "other than the entry")):
        data["scheduler"] = {"land": land}
        with pytest.raises(ValidationError, match=msg):
            WorkflowSpec.model_validate(data)


def test_cli_run_only_takes_no_land(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    data = _exec_workflow().model_dump(mode="json", exclude_none=True)
    data["modules"]["merge"]["cmd"] = "touch landed"
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    args = ["--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")]
    res = CliRunner().invoke(app, ["run", str(wf_file), "--only", "T-1", "--no-land", *args])
    assert res.exit_code == 0, res.output
    assert not (tmp_path / "landed").exists()
    res = CliRunner().invoke(app, ["run", str(wf_file), "--only", "T-2", *args])
    assert res.exit_code == 0, res.output
    assert (tmp_path / "landed").exists()


# ------------------------------------------------------------------ #5 access level and template values


def test_merge_declares_base_write_and_plan_shows_it(tmp_path: Path) -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    assert wf.modules["merge"].access == "base-write" and wf.modules["merge"].lock == "base"
    steps = {(s.flow, s.step_id): s for s in build_plan(wf).steps}
    assert steps[("land", "merge")].access == "base-write"
    assert ("resolve", "resolve-conflicts") in steps

    wf_file = tmp_path / "workflow.yaml"
    data = _exec_workflow().model_dump(mode="json", exclude_none=True)
    data["modules"]["merge"]["access"] = "base-write"
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    _tasks(tmp_path / "tasks.yaml", "T-1")
    res = CliRunner().invoke(
        app,
        ["plan", str(wf_file), "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    row = next(line for line in res.output.splitlines() if "land" in line and "merge" in line)
    assert "base-write" in row


def test_base_and_lane_values_render_in_exec_commands(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wf = WorkflowSpec.model_validate(
        {
            "name": "values",
            "tasks": {"provider": "yaml"},
            "modules": {"show": {"type": "exec", "cmd": "echo {{base.ref}} {{base.dir}} {{lane.branch}} > values.txt"}},
            "flows": {"build": [{"use": "show"}]},
        }
    )
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    engine = _engine(wf, tmp_path, tasks, FakeHarness({}), workspace=build_workspace_provider(repo))
    assert asyncio.run(engine.run(only_task="T-1")).ok
    values = (repo / ".dopflow" / "worktrees" / "lane-T-1" / "values.txt").read_text(encoding="utf-8").split()
    assert values == ["main", str(repo.resolve()), "dop/lane-T-1"]


# ------------------------------------------------------------------ #7 shipped configuration


def test_dopflow_yaml_lands_through_the_rebase_and_resolve_flows() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    assert wf.scheduler.land == "land"
    assert [s.use for s in wf.flows["land"]] == [
        "rebase",
        "gate",
        "base-clean",
        "merge",
        "wave-pr-draft",
        "ci-wait",
        "wave-pr-ready",
        "close-prs",
    ]
    assert [s.when for s in wf.flows["land"][-4:]] == [
        "run.id == wave.id",
        "run.id == wave.id",
        "run.id == wave.id",
        "run.id == wave.id",
    ]
    assert [s.use for s in wf.flows["resolve"]] == [
        "resolve-conflicts",
        "rebase-check",
        "gate",
        "resolve-review",
        "lane-commit-message",
        "reword-last-commit",
    ]
    assert wf.modules["resolve-conflicts"].prompt == "prompts/resolve-conflicts.md"
    assert (REPO / "prompts" / "resolve-conflicts.md").is_file()
    reference = (REPO / "docs" / "reference" / "scheduler.md").read_text(encoding="utf-8")
    assert "land: land" in reference and "merge --ff-only {{lane.branch}}" in reference


# ------------------------------------------------------------------ releasing a landed lane


def _releases(outcome: Any) -> list[tuple[bool, str]]:
    return [(ev.released, ev.reason) for ev in _events(outcome) if isinstance(ev, LaneReleaseEvent)]


def _lane_left(repo: Path) -> tuple[bool, bool]:
    """`(worktree registered, branch exists)` of lane `lane-T-1`."""
    lane = (repo / ".dopflow" / "worktrees" / "lane-T-1").resolve()
    registered = f"worktree {lane}" in _git(repo, "worktree", "list", "--porcelain")
    branch = bool(_git(repo, "branch", "--list", "dop/lane-T-1"))
    return registered, branch


def test_a_landed_clean_lane_is_released_after_its_last_board_transition(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "lane.txt").write_text("lane\n", encoding="utf-8")
        return "done"

    harness = FakeHarness({"implement": implement, "review": _review, "commit-message": _commit_message})
    wf = _dopflow_yaml(release_landed=True)
    outcome = asyncio.run(_engine(wf, tmp_path, tasks, harness, workspace=build_workspace_provider(repo)).run(only_task="T-1"))
    assert outcome.ok, outcome.error
    assert _lane_left(repo) == (False, False)
    assert not (repo / ".dopflow" / "worktrees" / "lane-T-1").exists()
    assert (repo / "lane.txt").read_text(encoding="utf-8") == "lane\n"
    [(released, reason)] = _releases(outcome)
    assert released and "dop/lane-T-1" in reason
    events = _events(outcome)
    kinds = [ev.event for ev in events]
    assert kinds[-1] == "lane_release" and "board_transition" in kinds[:-1]
    # snapshot refs stay
    assert _git(repo, "for-each-ref", "refs/dop/snapshots/")


def _git_workflow(land_cmd: str, *, release_landed: bool | None = None) -> WorkflowSpec:
    """A build that commits a file in the lane, and a land flow running `land_cmd`."""
    scheduler: dict[str, Any] = {"land": "land"}
    if release_landed is not None:
        scheduler["release_landed"] = release_landed
    return WorkflowSpec.model_validate(
        {
            "name": "release-demo",
            "tasks": {"provider": "yaml"},
            "scheduler": scheduler,
            "modules": {
                "work": {
                    "type": "exec",
                    "cmd": "echo lane > lane.txt && git add lane.txt && "
                    "git -c user.name=dop -c user.email=dop@example.invalid commit -q -m lane",
                },
                "merge": {"type": "exec", "access": "base-write", "cmd": land_cmd},
            },
            "flows": {"build": [{"use": "work"}], "land": [{"use": "merge"}]},
        }
    )


MERGE = "git -C {{base.dir}} merge -q --ff-only {{lane.branch}}"


@pytest.mark.parametrize(
    ("land_cmd", "release_landed", "land", "ok", "why"),
    [
        (f"{MERGE} && touch stray.txt", None, True, True, "uncommitted changes: ?? stray.txt"),
        ("true", None, True, True, "main does not contain the lane's HEAD"),
        ("false", None, True, False, "the run failed"),
        (MERGE, None, False, True, "the run did not land (--no-land)"),
        (MERGE, False, True, True, "scheduler.release_landed is false"),
    ],
    ids=["dirty", "unmerged", "failed", "no-land", "release-off"],
)
def test_a_lane_that_is_not_safe_to_release_stays_and_the_run_journals_why(
    tmp_path: Path, land_cmd: str, release_landed: bool | None, land: bool, ok: bool, why: str
) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    engine = _engine(
        _git_workflow(land_cmd, release_landed=release_landed),
        tmp_path,
        tasks,
        FakeHarness({}),
        workspace=build_workspace_provider(repo),
        land=land,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok is ok, outcome.error
    assert _lane_left(repo) == (True, True)
    [(released, reason)] = _releases(outcome)
    assert not released and why in reason


def test_a_clean_merged_lane_of_the_plain_workflow_is_released(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    engine = _engine(_git_workflow(MERGE), tmp_path, tasks, FakeHarness({}), workspace=build_workspace_provider(repo))
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    assert _lane_left(repo) == (False, False)
    assert [r for r, _ in _releases(outcome)] == [True]


def test_a_workspace_provider_that_keeps_directories_journals_why(tmp_path: Path) -> None:
    async def ok(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    workspace = FakeWorkspaceProvider(tmp_path / "lanes", shared=False)
    engine = _engine(_exec_workflow(), tmp_path, tasks, FakeHarness({}), workspace=workspace, exec_runner=ok)
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok
    assert (tmp_path / "lanes" / "lane-T-1").is_dir()
    assert _releases(outcome) == [(False, "the fake workspace provider keeps its directories")]


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_release_landed_takes_a_boolean_only(tmp_path: Path, value: Any) -> None:
    data = _exec_workflow().model_dump(mode="json", exclude_none=True)
    data["scheduler"]["release_landed"] = value
    with pytest.raises(ValidationError, match="release_landed"):
        WorkflowSpec.model_validate(data)
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf_file)], env={"COLUMNS": "300"})
    assert res.exit_code == 1 and "release_landed" in res.output


def test_the_branch_is_deleted_where_the_base_is_checked_out(tmp_path: Path) -> None:
    """The repo is on another branch and the base `release-base` is checked out in its own
    worktree: `git branch -d` asks that worktree's HEAD whether the lane is merged."""
    repo = _repo(tmp_path)
    _git(repo, "branch", "release-base")
    base_checkout = tmp_path / "base-checkout"
    _git(repo, "worktree", "add", "-q", str(base_checkout), "release-base")
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    land_cmd = f"git -C {base_checkout} merge -q --ff-only {{{{lane.branch}}}}"
    engine = StepEngine(
        _git_workflow(land_cmd),
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=build_workspace_provider(repo),
        harness_factory=lambda name: FakeHarness({}),
        workflow_dir=REPO,
        base_ref="release-base",
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error
    assert _git(repo, "branch", "--show-current") == "main"
    assert _lane_left(repo) == (False, False)
    [(released, reason)] = _releases(outcome)
    assert released and "kept branch" not in reason


def test_dopflow_yaml_declares_rebase_moved_and_guards_land_gate() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    assert wf.modules["rebase"].outputs == ["rebase.moved"]
    land_gate = next(s for s in wf.flows["land"] if s.step_id == "gate")
    assert land_gate.when == "rebase.moved"
    res = CliRunner().invoke(app, ["validate", str(REPO / "dopflow.yaml")])
    assert res.exit_code == 0, res.output


def test_land_gate_is_skipped_when_rebase_is_a_noop(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "lane.txt").write_text("from lane\n", encoding="utf-8")
        return "done"

    async def review(req: SessionRequest) -> str:
        return _fenced({"review.findings": [], "review.criteria": []})

    harness = FakeHarness({"implement": implement, "review": review, "commit-message": _commit_message})
    engine = _engine(_dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo))
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error

    events = _events(outcome)
    rebase = next(ev for ev in events if isinstance(ev, NodeCompletedEvent) and ev.node_id == "land/rebase")
    assert rebase.outputs == {"rebase.moved": False}
    assert "land/gate" not in [node for node, _ in _ended(events)]
    assert not any(isinstance(ev, NodeStartedEvent) and ev.node_id == "land/gate" for ev in events)


def test_land_gate_runs_when_rebase_moves_head(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")

    async def implement(req: SessionRequest) -> str:
        (req.cwd / "lane.txt").write_text("from lane\n", encoding="utf-8")
        (repo / "base.txt").write_text("from base\n", encoding="utf-8")
        _git(repo, "add", "base.txt")
        _git(repo, "commit", "-q", "-m", "base moves")
        return "done"

    async def review(req: SessionRequest) -> str:
        return _fenced({"review.findings": [], "review.criteria": []})

    harness = FakeHarness({"implement": implement, "review": review, "commit-message": _commit_message})
    engine = _engine(_dopflow_yaml(), tmp_path, tasks, harness, workspace=build_workspace_provider(repo))
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome.error

    events = _events(outcome)
    rebase = next(ev for ev in events if isinstance(ev, NodeCompletedEvent) and ev.node_id == "land/rebase")
    assert rebase.outputs == {"rebase.moved": True}
    assert ("land/gate", True) in _ended(events)
