"""The base of a run is resolved once at its start and journaled: switching the branch in the main
checkout never changes where the run lands, and a restarted node goes back to the state it started
on, not to the base."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from dopflow.engine import StepEngine
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunStartedEvent,
)
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow_git_worktree.workspace import GitWorktreeProvider
from dopflow_yaml.provider import YamlTaskProvider

T0 = 1_700_000_000.0

Handler = Callable[[SessionRequest], Awaitable[SessionResult]]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _commit(repo: Path, name: str, message: str) -> None:
    (repo / name).write_text(message + "\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)


def _subjects(repo: Path, ref: str) -> list[str]:
    return _git(repo, "log", "--format=%s", ref).splitlines()


def _files(repo: Path, ref: str) -> set[str]:
    return set(_git(repo, "ls-tree", "--name-only", "-r", ref).splitlines())


def _tasks(path: Path, *ids: str) -> YamlTaskProvider:
    if not path.exists():
        path.write_text(
            yaml.safe_dump({"tasks": [{"id": i, "title": i, "status": "ready"} for i in ids]}), encoding="utf-8"
        )
    return YamlTaskProvider(path)


class _Harness:
    name = "claude"
    supports_subagents = False

    def __init__(self, handler: Handler) -> None:
        self.handler = handler

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        return await self.handler(req)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _ok(session: str = "s") -> SessionResult:
    return SessionResult(ok=True, session_id=session, text="done")


def _limited(session: str = "s-limited") -> SessionResult:
    return SessionResult(
        ok=False,
        session_id=session,
        end_kind="limit",
        error="usage limit reached",
        rate=RateWindow(status="rejected", five_hour_resets_at=int(T0) + 3600),
    )


def _router() -> PolicyRouter:
    accounts = {name: {"harness": "claude", "models": {"task": "opus"}} for name in ("acct-a", "acct-b")}
    policy = PolicySpec.model_validate(
        {
            "accounts": accounts,
            "routes": {"task:standard": ["acct-a", "acct-b"]},
            "policy": {"wait_for_reset_up_to_min": 10},
        }
    )
    return PolicyRouter(policy, clock=lambda: T0)


def _engine(tmp_path: Path, repo: Path, wf: WorkflowSpec, handler: Handler, **options: Any) -> StepEngine:
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_tasks(tmp_path / "tasks.yaml", "T-1"),
        workspace=GitWorktreeProvider(repo),
        harness_factory=lambda name: _Harness(handler),
        **options,
    )


def _events(tmp_path: Path, run_id: str) -> list[Any]:
    return EventJournal(tmp_path / "runs" / run_id).read_events()


def _status(tmp_path: Path) -> str:
    return YamlTaskProvider(tmp_path / "tasks.yaml").get_task("T-1").status


# ------------------------------------------------------------------ where a run lands

MODULES: dict[str, Any] = {
    "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "implement"},
    "commit": {"type": "exec", "cmd": "git add -A && git commit -qm {{task.id}}"},
    "rebase": {"type": "exec", "cmd": "git rebase -q {{base.ref}}"},
    "merge": {
        "type": "exec",
        "access": "base-write",
        "cmd": "git -C {{base.dir}} merge -q --ff-only {{lane.branch}}",
    },
}
TRANSITIONS = {"provider": "yaml", "transitions": {"landed": {"to": "done"}}}


def _land_wf(**scheduler: Any) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "land",
            "tasks": TRANSITIONS,
            "scheduler": {"land": "land", **scheduler},
            "modules": MODULES,
            "flows": {"build": [{"use": "impl"}, {"use": "commit"}], "land": [{"use": "rebase"}, {"use": "merge"}]},
        }
    )


def _wave_wf(**scheduler: Any) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "wave",
            "entry": "wave",
            "tasks": TRANSITIONS,
            "scheduler": {"land": "land", **scheduler},
            "modules": MODULES,
            "flows": {
                "wave": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "impl"}, {"use": "commit"}],
                "land": [{"use": "rebase"}, {"use": "merge"}],
            },
        }
    )


def _switching(repo: Path, *switch: str) -> Handler:
    """An agent that writes the task's file while the operator switches the main checkout."""

    async def handler(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        _git(repo, "checkout", "-q", *switch)
        return _ok()

    return handler


def test_a_run_journals_the_base_it_resolved_at_its_start(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    start = _git(repo, "rev-parse", "main")

    async def handler(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        return _ok()

    outcome = asyncio.run(_engine(tmp_path, repo, _land_wf(), handler).run(only_task="T-1"))

    assert outcome.ok and outcome.landed, outcome.error
    started = next(e for e in _events(tmp_path, outcome.run_id) if isinstance(e, RunStartedEvent))
    assert started.run_base is not None
    assert (started.run_base.name, started.run_base.commit, started.run_base.branch) == ("main", start, "main")


def test_switching_the_branch_during_a_run_parks_the_landing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    start = _git(repo, "rev-parse", "main")

    outcome = asyncio.run(
        _engine(tmp_path, repo, _land_wf(), _switching(repo, "-b", "feature")).run(only_task="T-1")
    )

    assert outcome.parked is True and outcome.ok is False, outcome.error
    assert "main" in (outcome.error or "") and "feature" in (outcome.error or "")
    assert _git(repo, "rev-parse", "main") == start
    assert _git(repo, "rev-parse", "feature") == start
    assert _status(tmp_path) == "in_progress"
    waits = [e for e in _events(tmp_path, outcome.run_id) if isinstance(e, NodeWaitingEvent)]
    assert [w.node_id for w in waits] == ["land/merge"]

    # back on the target branch, a resume lands there
    _git(repo, "checkout", "-q", "main")

    async def unexpected(req: SessionRequest) -> SessionResult:
        raise AssertionError("the finished agent node does not run again")

    resumed = asyncio.run(_engine(tmp_path, repo, _land_wf(), unexpected).run(only_task="T-1"))

    assert resumed.resumed and resumed.ok and resumed.landed, resumed.error
    assert "work.txt" in _files(repo, "main")
    assert _status(tmp_path) == "done"


def test_a_resume_reads_the_base_from_the_journal(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    async def crash(req: SessionRequest) -> SessionResult:
        raise asyncio.CancelledError

    try:
        asyncio.run(_engine(tmp_path, repo, _land_wf(), crash).run(only_task="T-1"))
    except asyncio.CancelledError:
        pass

    _git(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, "private.txt", "private wip")
    seen: list[str] = []
    wf = _land_wf()
    wf.modules["impl"].prompt = "review against {{base.ref}}"

    async def handler(req: SessionRequest) -> SessionResult:
        seen.append(req.prompt)
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        return _ok()

    outcome = asyncio.run(_engine(tmp_path, repo, wf, handler).run(only_task="T-1"))

    assert outcome.resumed and outcome.parked, outcome.error
    assert seen == ["review against main"]
    starts = [e for e in _events(tmp_path, outcome.run_id) if isinstance(e, RunStartedEvent)]
    assert [s.run_base.name for s in starts if s.run_base] == ["main", "main"]
    assert "work.txt" not in _files(repo, "feature")


def test_a_target_branch_deleted_during_a_run_parks_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    async def handler(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        _git(repo, "checkout", "-q", "-b", "feature")
        _git(repo, "branch", "-q", "-D", "main")
        return _ok()

    outcome = asyncio.run(_engine(tmp_path, repo, _land_wf(), handler).run(only_task="T-1"))

    assert outcome.parked is True, outcome.error
    assert "work.txt" not in _files(repo, "feature")


def test_a_run_started_on_a_detached_head_parks_once_a_branch_is_checked_out(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "--detach")

    outcome = asyncio.run(_engine(tmp_path, repo, _land_wf(), _switching(repo, "main")).run(only_task="T-1"))

    assert outcome.parked is True, outcome.error
    assert "work.txt" not in _files(repo, "main")


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_switching_the_branch_during_a_wave_parks_the_wave_landing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    start = _git(repo, "rev-parse", "main")

    outcome = asyncio.run(
        _engine(tmp_path, repo, _wave_wf(), _switching(repo, "-b", "feature")).run_wave()
    )

    assert outcome.parked is True and outcome.ok is False, outcome.error
    assert _git(repo, "rev-parse", "main") == start
    assert _git(repo, "rev-parse", "feature") == start
    assert _status(tmp_path) != "done"

    _git(repo, "checkout", "-q", "main")

    async def unexpected(req: SessionRequest) -> SessionResult:
        raise AssertionError("the landed unit does not run again")

    resumed = asyncio.run(_engine(tmp_path, repo, _wave_wf(), unexpected).run_wave(resume=True))

    assert resumed.ok, resumed.error
    assert "work.txt" in _files(repo, "main")
    assert _status(tmp_path) == "done"


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_the_integration_branch_is_cut_from_the_base_of_the_wave_start(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    async def handler(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        _git(repo, "checkout", "-q", "-b", "feature")
        _commit(repo, "private.txt", "private wip")
        return _ok()

    wf = _wave_wf(land_branch="wave/{{wave.id}}")
    outcome = asyncio.run(_engine(tmp_path, repo, wf, handler).run_wave())

    assert outcome.ok, outcome.error
    assert _subjects(repo, f"wave/{outcome.run_id}") == ["T-1", "base"]


def test_a_land_flow_writes_the_checkout_that_has_the_target_branch(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    other = tmp_path / "other"

    async def handler(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        _git(repo, "checkout", "-q", "-b", "feature")
        _git(repo, "worktree", "add", "-q", str(other), "main")
        return _ok()

    outcome = asyncio.run(_engine(tmp_path, repo, _land_wf(), handler).run(only_task="T-1"))

    assert outcome.ok and outcome.landed, outcome.error
    assert (other / "work.txt").is_file()
    assert "work.txt" not in _files(repo, "feature")


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_a_wave_parks_when_the_operator_checks_out_its_integration_branch(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    wf = _wave_wf(land_branch="integration")

    async def checks_out_integration(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        _git(repo, "checkout", "-q", "-b", "integration")
        return _ok()

    outcome = asyncio.run(_engine(tmp_path, repo, wf, checks_out_integration).run_wave())

    assert outcome.parked is True, outcome.error
    assert _subjects(repo, "integration") == ["base"]


def test_a_resume_renders_the_integration_branch_as_the_first_start_did(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wf = _land_wf(land_branch="integration/{{base.ref}}")

    async def crash(req: SessionRequest) -> SessionResult:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_engine(tmp_path, repo, wf, crash, base_ref="main").run(only_task="T-1"))

    async def handler(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        return _ok()

    # resumed without `--base-ref`, which then reads `HEAD`
    outcome = asyncio.run(_engine(tmp_path, repo, wf, handler).run(only_task="T-1"))

    assert outcome.resumed and outcome.ok and outcome.landed, outcome.error
    assert "work.txt" in _files(repo, "integration/main")
    branches = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/integration/")
    assert branches.splitlines() == ["integration/main"]


def _deleting_main(repo: Path) -> Handler:
    async def handler(req: SessionRequest) -> SessionResult:
        (req.cwd / "work.txt").write_text("work\n", encoding="utf-8")
        _git(repo, "checkout", "-q", "-b", "feature")
        _git(repo, "branch", "-q", "-D", "main")
        return _ok()

    return handler


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_a_wave_parks_when_its_base_is_gone_and_the_integration_branch_is_still_to_be_cut(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    start = _git(repo, "rev-parse", "main")
    wf = _wave_wf(land_branch="integration")

    outcome = asyncio.run(_engine(tmp_path, repo, wf, _deleting_main(repo)).run_wave())

    assert outcome.parked is True, outcome.error
    assert "main" in (outcome.error or "")
    assert _status(tmp_path) != "blocked"

    _git(repo, "branch", "main", start)

    async def unexpected(req: SessionRequest) -> SessionResult:
        raise AssertionError("the landed unit does not run again")

    resumed = asyncio.run(_engine(tmp_path, repo, wf, unexpected).run_wave(resume=True))

    assert resumed.ok, resumed.error
    assert "work.txt" in _files(repo, "integration")


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_a_wave_lands_on_an_existing_integration_branch_when_its_base_is_gone(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "branch", "integration")
    wf = _wave_wf(land_branch="integration")

    outcome = asyncio.run(_engine(tmp_path, repo, wf, _deleting_main(repo)).run_wave())

    assert outcome.ok, outcome.error
    assert "work.txt" in _files(repo, "integration")


# ------------------------------------------------------------------ restart


def _restart_wf(*steps: dict[str, Any], access: str = "worktree-write") -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "restart",
            "modules": {
                # an earlier task's commit, then work the node starts on that no commit holds yet
                "earlier": {
                    "type": "exec",
                    "cmd": (
                        "echo one > earlier.txt && git add earlier.txt && git commit -qm earlier "
                        "&& echo two > pending.txt && echo edit >> README.md"
                    ),
                },
                "node": {"type": "agent", "requires": "llm(task:standard)", "prompt": "go", "access": access},
            },
            "flows": {"build": [{"use": "earlier"}, {"use": "node"}, *steps]},
        }
    )


def _state(cwd: Path) -> tuple[list[str], list[str]]:
    status = sorted(line.strip() for line in _git(cwd, "status", "--porcelain").splitlines())
    return _subjects(cwd, "HEAD"), status


STARTED_ON = (["earlier", "base"], ["?? pending.txt", "M README.md"])


def _scribble(cwd: Path) -> None:
    """What a session that hits a limit half way leaves behind."""
    (cwd / "partial.txt").write_text("partial\n", encoding="utf-8")
    (cwd / "pending.txt").write_text("overwritten\n", encoding="utf-8")
    (cwd / "README.md").unlink()
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-qm", "half done")
    (cwd / "scratch.txt").write_text("scratch\n", encoding="utf-8")


def test_a_restart_after_a_limit_brings_a_writing_node_back_to_its_own_start(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    seen: list[tuple[list[str], list[str]]] = []

    async def handler(req: SessionRequest) -> SessionResult:
        seen.append(_state(req.cwd))
        if len(seen) == 1:
            _scribble(req.cwd)
            return _limited()
        assert (req.cwd / "pending.txt").read_text(encoding="utf-8") == "two\n"
        assert (req.cwd / "README.md").read_text(encoding="utf-8") == "base\nedit\n"
        return _ok()

    engine = _engine(tmp_path, repo, _restart_wf(), handler, router=_router(), on_harness_switch="restart")
    outcome = asyncio.run(engine.run(only_task="T-1"))

    assert outcome.ok, outcome.error
    assert seen == [STARTED_ON, STARTED_ON]
    # the session's work is kept before it goes
    kept = _git(repo, "for-each-ref", "--format=%(refname)", "refs/dop/kept/")
    assert any("half done" in _git(repo, "log", "--format=%s", ref) for ref in kept.splitlines())


def test_a_restart_on_resume_reads_the_start_of_the_node_from_the_journal(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    async def interrupted(req: SessionRequest) -> SessionResult:
        _scribble(req.cwd)
        return _limited()

    engine = _engine(tmp_path, repo, _restart_wf(), interrupted, router=_router(), on_harness_switch="park")
    parked = asyncio.run(engine.run(only_task="T-1"))
    assert parked.parked, parked.error

    seen: list[tuple[list[str], list[str]]] = []

    async def handler(req: SessionRequest) -> SessionResult:
        seen.append(_state(req.cwd))
        return _ok()

    router = _router()
    router.report_limit("acct-a", resets_at=int(T0) + 3600)
    engine = _engine(tmp_path, repo, _restart_wf(), handler, router=router, on_harness_switch="restart")
    outcome = asyncio.run(engine.run(only_task="T-1"))

    assert outcome.resumed and outcome.ok, outcome.error
    assert seen == [STARTED_ON]
    starts = [e for e in _events(tmp_path, outcome.run_id) if isinstance(e, NodeStartedEvent) and e.module == "node"]
    assert [s.switch_mode for s in starts] == [None, "restart"]


def test_a_restart_on_resume_measures_the_nodes_commits_from_the_restored_head(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    async def interrupted(req: SessionRequest) -> SessionResult:
        _scribble(req.cwd)
        return _limited()

    engine = _engine(tmp_path, repo, _restart_wf(), interrupted, router=_router(), on_harness_switch="park")
    assert asyncio.run(engine.run(only_task="T-1")).parked

    async def handler(req: SessionRequest) -> SessionResult:
        _commit(req.cwd, "redone.txt", "redone")
        return _ok()

    router = _router()
    router.report_limit("acct-a", resets_at=int(T0) + 3600)
    engine = _engine(tmp_path, repo, _restart_wf(), handler, router=router, on_harness_switch="restart")
    outcome = asyncio.run(engine.run(only_task="T-1"))

    assert outcome.ok, outcome.error
    done = [
        e
        for e in _events(tmp_path, outcome.run_id)
        if isinstance(e, NodeCompletedEvent) and e.node_id == "build/node"
    ]
    assert len(done) == 1 and done[0].head is not None
    assert done[0].commit_size is not None
    assert (done[0].commit_size.files, done[0].commit_size.added) == (1, 1)


def test_a_restart_that_cannot_restore_the_start_parks_and_keeps_the_lane(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    async def handler(req: SessionRequest) -> SessionResult:
        _git(req.cwd, "checkout", "-q", "-b", "elsewhere")
        return _limited()

    engine = _engine(tmp_path, repo, _restart_wf(), handler, router=_router(), on_harness_switch="restart")
    outcome = asyncio.run(engine.run(only_task="T-1"))

    assert outcome.parked is True, outcome.error
    assert "elsewhere" in (outcome.error or "")
    lane = repo / ".dopflow" / "worktrees" / "lane-T-1"
    assert (lane / "pending.txt").is_file()


def test_a_restarted_read_only_node_resets_nothing_and_sees_the_same_diff(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    def recording(seen: list[tuple[tuple[list[str], list[str]], str]]) -> Handler:
        async def handler(req: SessionRequest) -> SessionResult:
            seen.append((_state(req.cwd), _git(req.cwd, "diff", "main")))
            return _limited() if len(seen) == 1 else _ok()

        return handler

    for read_only in (None, "disposable-checkout"):
        seen: list[tuple[tuple[list[str], list[str]], str]] = []
        home = tmp_path / str(read_only)
        home.mkdir()
        engine = _engine(
            home,
            repo,
            _restart_wf(access="read-only"),
            recording(seen),
            router=_router(),
            on_harness_switch="restart",
            read_only=read_only,
        )
        outcome = asyncio.run(engine.run(only_task="T-1"))

        assert outcome.ok, outcome.error
        assert seen[0][0] == STARTED_ON
        assert seen[1] == seen[0]
        _git(repo, "worktree", "remove", "--force", str(repo / ".dopflow" / "worktrees" / "lane-T-1"))
        _git(repo, "branch", "-q", "-D", "dop/lane-T-1")
