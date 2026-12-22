"""`journal.actor`: operator actions journal who acted, when the workflow turns it on."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
import test_wave as wave_tests
from test_close_run import _interrupted_run, _tasks_file
from typer.testing import CliRunner

from dopflow.actor import ActorMissing
from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.journal import EventJournal, RunStartedEvent
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.scheduler import Scheduler, SchedulerRefused
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def _repo(path: Path, *, name: str | None = "Ada", email: str | None = "ada@example.com") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    if name:
        _git(path, "config", "user.name", name)
    if email:
        _git(path, "config", "user.email", email)
    return path


class _Harness:
    capabilities: frozenset[str] = frozenset()
    name = "claude"

    def __init__(self) -> None:
        self.ran = 0

    async def run(self, request: SessionRequest, on_event: EventCallback | None = None) -> SessionResult:
        self.ran += 1
        return SessionResult(ok=True, session_id="s", text="done")


def _engine(tmp_path: Path, repo: Path, *, actor: bool, harness: _Harness) -> StepEngine:
    wf = WorkflowSpec.model_validate(
        {
            "name": "actor-demo",
            "tasks": {"provider": "yaml"},
            "journal": {"actor": actor},
            "modules": {"impl": {"type": "agent", "requires": "llm(task)", "prompt": "work"}},
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    tasks = FakeTaskProvider([{"id": "T-1", "title": "T-1", "status": "ready"}])
    return StepEngine(
        wf,
        workspace=FakeWorkspaceProvider(repo),
        tasks=tasks,
        runs_dir=tmp_path / "runs",
        workflow_dir=repo,
        installed_harnesses=["claude"],
        harness_factory=lambda _name: harness,
        land=False,
    )


def _events(tmp_path: Path) -> list[dict[str, object]]:
    lines: list[dict[str, object]] = []
    for path in (tmp_path / "runs").glob("*/events.jsonl"):
        lines += [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return lines


def test_actor_off_journals_no_actor(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    engine = _engine(tmp_path, repo, actor=False, harness=_Harness())
    asyncio.run(engine.run(only_task="T-1"))
    events = _events(tmp_path)
    assert events and all("actor" not in ev for ev in events)


def test_actor_on_journals_git_identity_at_start_and_resume(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    engine = _engine(tmp_path, repo, actor=True, harness=_Harness())
    outcome = asyncio.run(engine.run(only_task="T-1"))
    starts = [e for e in _events(tmp_path) if e["event"] == "run_started"]
    assert starts[0]["actor"] == {"name": "Ada", "email": "ada@example.com"}
    assert [e for e in _events(tmp_path) if "actor" in e] == starts

    # a resume journals its own run_started, with the identity at that moment
    journal = EventJournal(tmp_path / "runs" / outcome.run_id)
    (tmp_path / "runs" / outcome.run_id / "events.jsonl").write_text(
        "".join(
            ln + "\n"
            for ln in journal.events_path.read_text(encoding="utf-8").splitlines()
            if '"run_completed"' not in ln
        ),
        encoding="utf-8",
    )
    _git(repo, "config", "user.name", "Grace")
    asyncio.run(engine.run(only_task="T-1", run_id=outcome.run_id))
    resumed = [e for e in _events(tmp_path) if e["event"] == "run_started" and e["resumed"]]
    assert resumed[0]["actor"] == {"name": "Grace", "email": "ada@example.com"}


@pytest.mark.parametrize("missing", ["user.name", "user.email"])
def test_actor_on_without_git_identity_stops_before_first_node(
    tmp_path: Path, missing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    repo = _repo(tmp_path / "repo", name=None if missing == "user.name" else "Ada",
                 email=None if missing == "user.email" else "ada@example.com")
    harness = _Harness()
    engine = _engine(tmp_path, repo, actor=True, harness=harness)
    with pytest.raises(ActorMissing, match=missing.replace(".", r"\.")):
        asyncio.run(engine.run(only_task="T-1"))
    assert harness.ran == 0 and _events(tmp_path) == []


def test_close_journals_actor_of_a_run_that_records_actors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "repo")
    runs_dir = tmp_path / "runs"
    plain = _interrupted_run(runs_dir, "20261210-1000-aaaa", "T-1")
    recording = _interrupted_run(runs_dir, "20261210-1001-bbbb", "T-2")
    recording.events_path.write_text(
        recording.events_path.read_text(encoding="utf-8").replace(
            '"entry":"build"', '"entry":"build","actor":{"name":"Old","email":"old@example.com"}', 1
        ),
        encoding="utf-8",
    )
    assert isinstance(recording.read_events()[0], RunStartedEvent) and recording.read_events()[0].actor
    monkeypatch.chdir(repo)
    runner = CliRunner()
    for run_id in ("20261210-1000-aaaa", "20261210-1001-bbbb"):
        assert runner.invoke(app, ["close", run_id, "--runs-dir", str(runs_dir)]).exit_code == 0
    assert "actor" not in plain.events_path.read_text(encoding="utf-8")
    assert recording.read_events()[-1].model_dump()["actor"] == {"name": "Ada", "email": "ada@example.com"}

    # a missing key stops the close and names the key
    third = _interrupted_run(runs_dir, "20261210-1002-cccc", "T-3")
    third.events_path.write_text(
        third.events_path.read_text(encoding="utf-8").replace(
            '"entry":"build"', '"entry":"build","actor":{"name":"Old","email":"o@example.com"}', 1
        ),
        encoding="utf-8",
    )
    _git(repo, "config", "--unset", "user.email")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    res = runner.invoke(app, ["close", "20261210-1002-cccc", "--runs-dir", str(runs_dir)])
    assert res.exit_code == 1 and "user.email" in res.output
    assert third.reconstruct().status != "closed"


def _wave_engine(tmp_path: Path, repo: Path, *, actor: bool) -> StepEngine:
    tmp_path.mkdir(parents=True, exist_ok=True)
    tasks = wave_tests._tasks(tmp_path / "wtasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    data = wave_tests._data(journal={"actor": actor})
    engine = wave_tests._engine(
        WorkflowSpec.model_validate(data), tmp_path, tasks, wave_tests.FakeHarness(), wave_tests.Execs()
    )
    engine.workflow_dir = repo
    return engine


@pytest.mark.usefixtures("pool_order")
def test_a_wave_and_its_unit_runs_journal_the_actor_only_when_on(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    on = asyncio.run(_wave_engine(tmp_path / "on", repo, actor=True).run_wave())
    off = asyncio.run(_wave_engine(tmp_path / "off", repo, actor=False).run_wave())
    for outcome, expected in ((on, {"name": "Ada", "email": "ada@example.com"}), (off, None)):
        runs_dir = outcome.events_path.parent.parent
        starts = [
            e
            for p in runs_dir.glob("*/events.jsonl")
            for e in map(json.loads, p.read_text(encoding="utf-8").splitlines())
            if e["event"] == "run_started"
        ]
        assert len(starts) == 3  # the wave and its two unit runs
        assert [e.get("actor") for e in starts] == [expected] * 3


@pytest.mark.usefixtures("pool_order")
def test_closing_a_wave_run_records_the_actor_on_its_unit_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "repo")
    outcome = asyncio.run(_wave_engine(tmp_path, repo, actor=True).run_wave())
    runs_dir = outcome.events_path.parent.parent
    for path in runs_dir.glob("*/events.jsonl"):  # the wave and its units end unfinished
        kept = [ln for ln in path.read_text(encoding="utf-8").splitlines() if '"run_completed"' not in ln]
        path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    res = CliRunner().invoke(app, ["close", outcome.run_id, "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output
    closed = [
        json.loads(ln)
        for p in runs_dir.glob("*/events.jsonl")
        for ln in p.read_text(encoding="utf-8").splitlines()
        if '"run_closed"' in ln
    ]
    assert len(closed) == 3
    assert all(e["actor"] == {"name": "Ada", "email": "ada@example.com"} for e in closed)


def test_a_run_again_after_a_close_journals_its_actor(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    engine = _engine(tmp_path, repo, actor=True, harness=_Harness())
    first = asyncio.run(engine.run(only_task="T-1"))
    _tasks_file(tmp_path / "tasks.yaml", {"id": "T-1"})  # the task is ready again
    again = asyncio.run(_engine(tmp_path, repo, actor=True, harness=_Harness()).run(only_task="T-1"))
    assert again.run_id != first.run_id
    starts = [e for e in _events(tmp_path) if e["event"] == "run_started"]
    assert len(starts) == 2 and all(e["actor"]["name"] == "Ada" for e in starts)  # type: ignore[index]


def test_the_scheduler_refuses_once_when_the_actor_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    repo = _repo(tmp_path / "repo", name="Ada", email=None)
    engine = _engine(tmp_path, repo, actor=True, harness=_Harness())
    with pytest.raises(SchedulerRefused, match=r"user\.email"):
        asyncio.run(Scheduler(engine, tasks=engine.tasks).run())
    assert _events(tmp_path) == []
