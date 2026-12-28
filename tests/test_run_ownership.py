"""One process owns a run: a second `dop run`, `dop resume` or `dop close` is refused while the
owner lives, and the ownership ends with the owner."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner, Result

from dopflow.cli import app
from dopflow.journal import (
    EventJournal,
    RunClosedEvent,
    RunCloseError,
    RunStartedEvent,
    close_run,
    list_run_journals,
    scheduler_alive,
)
from dopflow.ownership import OwnedElsewhere, lane_lock, run_lock, runs_dir_lock
from dopflow.processes import process_identity

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="file locks and sessions are POSIX")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


@dataclass
class Project:
    """A git repository with a board of two tasks. A task's first `work` blocks until `release`;
    once one has started, every later one ends at once."""

    root: Path

    @property
    def repo(self) -> Path:
        return self.root / "repo"

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    @property
    def started(self) -> Path:
        return self.root / "started"

    @property
    def go(self) -> Path:
        return self.root / "go"

    def workflow(self, *, wave: bool = False) -> Path:
        cmd = (
            f"if [ -e {self.started} ]; then exit 0; fi; touch {self.started}; "
            f"while [ ! -e {self.go} ]; do sleep 0.1; done"
        )
        data: dict[str, Any] = {
            "name": "own",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"work": {"type": "exec", "cmd": cmd}},
            "flows": {"build": [{"use": "work"}]},
        }
        if wave:
            data["name"] = "own-wave"
            data["scheduler"] = {"land": "land"}
            data["modules"]["merge"] = {"type": "exec", "cmd": "true"}
            data["flows"] = {
                "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "work"}],
                "land": [{"use": "merge"}],
            }
        path = self.root / ("wave.yaml" if wave else "workflow.yaml")
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path

    def args(self, command: str, *extra: str, wave: bool = False) -> list[str]:
        args = [command, str(self.workflow(wave=wave)), "--tasks", str(self.root / "tasks.yaml")]
        args += ["--repo", str(self.repo), "--runs-dir", str(self.runs), "--policy", str(self.root / "policy.yaml")]
        return [*args, *extra]

    def spawn(self, args: list[str], log: str) -> subprocess.Popen[bytes]:
        with (self.root / log).open("wb") as out:
            return subprocess.Popen(
                [sys.executable, "-m", "dopflow", *args],
                cwd=self.repo,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Project]:
    p = Project(tmp_path)
    p.repo.mkdir()
    _git(p.repo, "init", "-b", "main")
    _git(p.repo, "config", "user.name", "Test")
    _git(p.repo, "config", "user.email", "test@example.com")
    (p.repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(p.repo, "add", "README.md")
    _git(p.repo, "commit", "-m", "initial")
    tasks = [{"id": t, "title": t, "status": "ready"} for t in ("T-1", "T-2")]
    (tmp_path / "tasks.yaml").write_text(yaml.safe_dump({"tasks": tasks}), encoding="utf-8")
    (tmp_path / "policy.yaml").write_text(yaml.safe_dump({"accounts": {"acct": {"harness": "claude"}}}), encoding="utf-8")
    try:
        yield p
    finally:
        p.go.touch()  # ends what still blocks, a killed owner's orphaned command included


def _invoke(*args: str) -> tuple[Result, str]:
    res = CliRunner().invoke(app, list(args))
    return res, " ".join(res.output.split())


def _wait(cond: Callable[[], bool], timeout: float = 60) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _runs(project: Project, task: str) -> list[EventJournal]:
    return [j for j in list_run_journals(project.runs) if j.reconstruct().only_task == task]


def test_a_second_run_resume_or_close_of_a_run_in_progress_is_refused_and_names_the_owner(project: Project) -> None:
    owner = project.spawn(project.args("run", "--only", "T-1"), "owner.log")
    try:
        assert _wait(project.started.exists), (project.root / "owner.log").read_text()
        [journal] = _runs(project, "T-1")
        named = f"pid {owner.pid} (dop run "

        for args in (project.args("run", "--only", "T-1"), project.args("resume"), project.args("run")):
            res, out = _invoke(*args)
            assert res.exit_code == 1, out
            assert named in out and journal.run_id in out, out

        res, out = _invoke("close", journal.run_id, "--runs-dir", str(project.runs))
        assert res.exit_code == 1, out
        assert named in out and "close failed" in out, out

        assert [j.run_id for j in _runs(project, "T-1")] == [journal.run_id]
        events = journal.read_events()
        assert [e.event for e in events].count("run_started") == 1
        assert not any(isinstance(e, RunClosedEvent) for e in events)
        # the scheduler that was refused T-1 still ran the other task
        assert _runs(project, "T-2")[0].reconstruct().status == "completed"
    finally:
        project.go.touch()
    assert owner.wait(timeout=60) == 0, (project.root / "owner.log").read_text()


def test_the_ownership_ends_with_the_owner_so_its_run_resumes_at_once(project: Project) -> None:
    owner = project.spawn(project.args("run", "--only", "T-1"), "owner.log")
    assert _wait(project.started.exists), (project.root / "owner.log").read_text()
    [journal] = _runs(project, "T-1")
    owner.send_signal(signal.SIGKILL)
    owner.wait(timeout=60)
    assert not project.go.exists()  # the command the owner started runs on, without the ownership

    res, out = _invoke(*project.args("run", "--only", "T-1"))
    assert res.exit_code == 0, out
    assert f"run {journal.run_id} (resumed): completed" in out


@pytest.mark.usefixtures("offline_harness_clis")
def test_of_two_waves_started_at_the_same_moment_exactly_one_proceeds(project: Project) -> None:
    args = project.args("run", wave=True)
    waves = {name: project.spawn(args, name) for name in ("first.log", "second.log")}
    try:
        assert _wait(lambda: project.started.exists() and any(p.poll() is not None for p in waves.values()))
        [(lost_log, lost)] = [(n, p) for n, p in waves.items() if p.poll() is not None]
        [(won_log, won)] = [(n, p) for n, p in waves.items() if p is not lost]
        refusal = " ".join((project.root / lost_log).read_text(encoding="utf-8").split())
        assert lost.returncode == 1 and f"another scheduler (pid {won.pid}" in refusal, refusal
    finally:
        project.go.touch()
    assert won.wait(timeout=60) == 0, (project.root / won_log).read_text()
    assert len([j for j in list_run_journals(project.runs) if j.reconstruct().wave_units is not None]) == 1


@pytest.mark.parametrize(("wave", "command"), [(True, "run"), (True, "resume"), (False, "run"), (False, "resume")])
def test_a_wave_or_scheduler_is_refused_before_the_other_one_wrote_its_state(
    project: Project, wave: bool, command: str
) -> None:
    with runs_dir_lock(project.runs):
        res, out = _invoke(*project.args(command, wave=wave))
    assert res.exit_code == 1 and f"another scheduler (pid {os.getpid()}" in out, out
    assert list_run_journals(project.runs) == []
    assert not (project.runs / "scheduler.json").exists()


def test_a_task_lane_is_owned_before_the_first_journal_event(project: Project) -> None:
    """Two fresh runs of one task started at once would share its lane."""
    with lane_lock(project.runs, "lane-T-1"):
        res, out = _invoke(*project.args("run", "--only", "T-1"))
    assert res.exit_code == 1 and "run refused" in out and f"pid {os.getpid()}" in out, out
    assert list_run_journals(project.runs) == []


def test_closing_a_wave_with_an_owned_unit_run_closes_nothing(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    wave = EventJournal(runs / "20261211-0900-aaaa")
    wave.append(RunStartedEvent(run_id=wave.run_id, workflow="w", entry="build", wave_units=["T-1"]))
    unit = EventJournal(runs / "20261211-0901-bbbb")
    unit.append(RunStartedEvent(run_id=unit.run_id, workflow="w", entry="build", only_task="T-1", wave_run=wave.run_id))
    with run_lock(runs, unit.run_id), pytest.raises(RunCloseError, match=unit.run_id):
        close_run(runs, wave.run_id)
    assert wave.reconstruct().status == "interrupted"
    assert unit.reconstruct().status == "interrupted"
    close_run(runs, wave.run_id)
    assert unit.reconstruct().status == "closed"


def test_a_lock_names_its_owner_and_is_free_after_release(tmp_path: Path) -> None:
    with run_lock(tmp_path, "r"):
        with pytest.raises(OwnedElsewhere) as refused, run_lock(tmp_path, "r"):
            pass
        assert refused.value.pid == os.getpid()
    with run_lock(tmp_path, "r"):
        pass
    assert not (tmp_path / "r").exists()  # a released lock leaves nothing behind


def test_scheduler_alive_compares_the_recorded_process_identity() -> None:
    pid = os.getpid()
    identity = process_identity(pid)
    assert scheduler_alive({"pid": pid, "process": identity})
    assert scheduler_alive({"pid": pid})  # nothing recorded to compare
    if identity is not None:  # /proc
        assert not scheduler_alive({"pid": pid, "process": "another-boot:1"})
    assert not scheduler_alive({"pid": pid, "process": identity, "stopped_at": "2026-12-23T00:00:00Z"})


def test_a_wave_whose_pid_another_process_took_over_is_interrupted(tmp_path: Path) -> None:
    from dopflow.engine import interrupted_waves

    wave = EventJournal(tmp_path / "20261211-0900-aaaa")
    wave.append(RunStartedEvent(run_id=wave.run_id, workflow="w", entry="build", wave_units=["T-1"]))
    state = {"pid": os.getppid(), "process": "another-boot:1", "wave": wave.run_id, "stopped_at": None}
    (tmp_path / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")
    assert [j.run_id for j in interrupted_waves(tmp_path)] == [wave.run_id]
