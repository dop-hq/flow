"""A run whose land step waits on the operator (a dirty base checkout in `land/base-clean`) parks
with that reason after a short wait, frees its scheduler lane so the next unit starts, posts the
reason on the board and in `dop status`, and continues at the land flow on `dop resume` without
rerunning agent nodes."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import ValidationError
from rich.console import Console
from test_land import (
    FakeHarness,
    _commit_message,
    _dopflow_yaml,
    _engine,
    _git,
    _lane_edits_readme_and_adds_new,
    _repo,
    _review,
    _tasks,
)
from typer.testing import CliRunner

from dopflow.cli import _print_wave, app
from dopflow.engine.wave import UnitEnd, WaveOutcome
from dopflow.journal import (
    EventJournal,
    NodeFailedEvent,
    NodeWaitingEvent,
    RunCompletedEvent,
    UnitRunParkedEvent,
    format_event,
)
from dopflow.protocols import SessionRequest
from dopflow.scheduler import Scheduler, read_state, render_status, status_json
from dopflow.schema import WorkflowSpec
from dopflow_git_worktree.workspace import GitWorktreeProvider
from dopflow_yaml.provider import YamlTaskProvider

RUNNER = CliRunner()


class CommentingYamlTasks(YamlTaskProvider):
    """A `YamlTaskProvider` that declares `can_comment` and records every board comment."""

    capabilities: ClassVar[set[str]] = {"can_create", "can_sync", "can_comment"}

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.comments: list[tuple[str, str]] = []

    def add_comment(self, task_id: str, body: str) -> None:
        self.comments.append((task_id, body))
        super().add_comment(task_id, body)


async def _lane_edits_other(req: SessionRequest) -> str:
    (req.cwd / "other.txt").write_text("from T-2\n", encoding="utf-8")
    return "done"


def test_park_on_exit_schema_validation() -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "park-exec",
            "modules": {"check": {"type": "exec", "cmd": "exit 75", "park_on_exit": 75}},
            "flows": {"build": [{"use": "check"}]},
        }
    )
    assert wf.modules["check"].park_on_exit == 75

    with pytest.raises(ValidationError, match="only an exec module may set park_on_exit"):
        WorkflowSpec.model_validate(
            {
                "name": "park-agent",
                "modules": {"impl": {"type": "agent", "prompt": "do it", "park_on_exit": 75}},
                "flows": {"build": [{"use": "impl"}]},
            }
        )

    with pytest.raises(ValidationError):
        WorkflowSpec.model_validate(
            {
                "name": "park-zero",
                "modules": {"check": {"type": "exec", "cmd": "exit 0", "park_on_exit": 0}},
                "flows": {"build": [{"use": "check"}]},
            }
        )


def test_base_clean_parks_naming_dirty_files_journals_it_and_scheduler_starts_next_unit(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / "README").write_text("operator's edit\n", encoding="utf-8")
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")

    async def implement(req: SessionRequest) -> str:
        if "T-1" in req.prompt:
            return await _lane_edits_readme_and_adds_new(req)
        return await _lane_edits_other(req)

    harness = FakeHarness({"implement": implement, "review": _review, "commit-message": _commit_message})
    wf = _dopflow_yaml(base_clean_wait="0", concurrency=1)
    engine = _engine(wf, tmp_path, tasks, harness, workspace=GitWorktreeProvider(repo))

    outcome = asyncio.run(Scheduler(engine, tasks=tasks, concurrency=1).run())

    # T-1 parks on dirty README and frees the single lane; T-2 starts and lands on main
    assert [(u.unit_id, u.parked, u.ok) for u in outcome.units] == [
        ("T-1", True, False),
        ("T-2", False, True),
    ]
    t1 = outcome.units[0]
    assert t1.parked_account is None and t1.parked_until is None
    assert t1.error is not None and "README" in t1.error
    assert t1.run_id is not None

    # T-1's journal records node_waiting on land/base-clean and neither node_failed nor run_completed
    t1_journal = EventJournal(tmp_path / "runs" / t1.run_id)
    t1_events = t1_journal.read_events()
    assert not [ev for ev in t1_events if isinstance(ev, NodeFailedEvent | RunCompletedEvent)]
    waits = [ev for ev in t1_events if isinstance(ev, NodeWaitingEvent)]
    assert len(waits) == 1
    assert waits[0].node_id == "land/base-clean"
    assert "README" in waits[0].reason
    assert t1_journal.reconstruct().status == "interrupted"

    # T-1 stays in_progress (not blocked); T-2 landed on main
    assert tasks.get_task("T-1").status == "in_progress"
    assert (repo / "other.txt").read_text(encoding="utf-8") == "from T-2\n"
    assert (repo / "README").read_text(encoding="utf-8") == "operator's edit\n"
    assert "README" in outcome.stop_reason and "T-1" in outcome.stop_reason


def test_dop_resume_continues_parked_run_at_land_flow_without_rerunning_agent_nodes(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / "README").write_text("operator's edit\n", encoding="utf-8")
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    agent_calls: list[str] = []

    def wrap(name: str, fn: Any) -> Any:
        async def _inner(req: SessionRequest) -> str:
            agent_calls.append(name)
            return await fn(req)

        return _inner

    harness = FakeHarness(
        {
            "implement": wrap("implement", _lane_edits_readme_and_adds_new),
            "review": wrap("review", _review),
            "commit-message": wrap("commit-message", _commit_message),
        }
    )
    wf = _dopflow_yaml(base_clean_wait="0")
    engine = _engine(wf, tmp_path, tasks, harness, workspace=GitWorktreeProvider(repo))

    parked = asyncio.run(engine.run(only_task="T-1"))
    assert parked.parked is True, parked.error
    assert agent_calls == ["implement", "review", "commit-message"]

    # Operator cleans the base checkout, then runs `dop resume` (Scheduler with pick_new=False)
    _git(repo, "checkout", "--", "README")
    agent_calls.clear()

    resumed_engine = _engine(wf, tmp_path, tasks, harness, workspace=GitWorktreeProvider(repo))
    resumed = asyncio.run(Scheduler(resumed_engine, tasks=tasks, pick_new=False).run())

    assert len(resumed.units) == 1
    u = resumed.units[0]
    assert (u.unit_id, u.resumed, u.ok, u.run_id) == ("T-1", True, True, parked.run_id)
    assert agent_calls == []  # no agent node reran on resume
    assert (repo / "README").read_text(encoding="utf-8") == "lane\n"
    assert (repo / "new.txt").is_file()


def test_dop_status_and_board_comment_name_the_parked_reason(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "README").write_text("operator's edit\n", encoding="utf-8")
    tasks_path = tmp_path / "tasks.yaml"
    _tasks(tasks_path, "T-1")
    tasks = CommentingYamlTasks(tasks_path)
    harness = FakeHarness(
        {"implement": _lane_edits_readme_and_adds_new, "review": _review, "commit-message": _commit_message}
    )
    wf = _dopflow_yaml(base_clean_wait="0", concurrency=1)
    engine = _engine(wf, tmp_path, tasks, harness, workspace=GitWorktreeProvider(repo))

    outcome = asyncio.run(Scheduler(engine, tasks=tasks, concurrency=1).run())
    assert len(outcome.units) == 1 and outcome.units[0].parked is True

    # Board comment names the parked reason (including the dirty file name)
    assert any(tid == "T-1" and "parked" in body and "README" in body for tid, body in tasks.comments), tasks.comments

    runs_dir = tmp_path / "runs"
    # Live/scheduler status view names the parked reason
    state = read_state(runs_dir)
    assert state is not None
    console = Console(width=200, record=True, file=io.StringIO())
    console.print(render_status(runs_dir, state))
    rendered = console.export_text()
    assert "parked:" in rendered and "README" in rendered

    # Standalone `dop status` and `dop status --json` name the parked reason
    res = RUNNER.invoke(app, ["status", "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output
    assert "Parked:" in res.output and "README" in res.output

    res_json = RUNNER.invoke(app, ["status", "--json", "--runs-dir", str(runs_dir)])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert payload["stop_reason"] is not None and "README" in payload["stop_reason"]
    assert status_json(runs_dir)["stop_reason"] == payload["stop_reason"]


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_pool_unit_park_on_exit_journals_reason_formats_event_and_prints_parked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dopflow import cli
    from dopflow.engine import StepEngine

    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    wf = WorkflowSpec.model_validate(
        {
            "name": "wave-park",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land"},
            "modules": {
                "check": {
                    "type": "exec",
                    "cmd": "echo 'dirty file: README.md' >&2; exit 75",
                    "park_on_exit": 75,
                },
                "noop": {"type": "exec", "cmd": "true"},
            },
            "flows": {
                "build": [{"id": "units", "type": "pool", "items": "wave.units", "concurrency": 1, "run": "unit"}],
                "unit": [{"use": "check"}],
                "land": [{"use": "noop"}],
            },
        }
    )
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=GitWorktreeProvider(repo),
        base_ref="main",
    )

    outcome = asyncio.run(engine.run_wave())

    assert outcome.parked is True and outcome.ok is False
    assert outcome.parked_account is None and outcome.parked_until is None
    assert outcome.error is not None
    assert "dirty file: README.md" in outcome.error
    assert "account limit" not in outcome.error

    wave_events = EventJournal(outcome.events_path.parent).read_events()
    parked_events = [ev for ev in wave_events if isinstance(ev, UnitRunParkedEvent)]
    assert len(parked_events) == 1
    ev = parked_events[0]
    assert ev.account is None and ev.until is None
    assert ev.reason is not None and "dirty file: README.md" in ev.reason

    formatted = format_event(ev)
    assert "dirty file: README.md" in formatted
    assert "an account" not in formatted

    # _print_wave prints `parked`, not `parked on quota`, for non-quota parked units
    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=200, no_color=True))
    monkeypatch.setattr(cli, "err_console", Console(file=err, width=200, no_color=True))
    _print_wave(
        WaveOutcome(
            run_id=outcome.run_id,
            ok=False,
            parked=True,
            error=outcome.error,
            units=[UnitEnd(unit_id="T-1", pool="units", run_id=ev.run_id, landed=False, status="interrupted", error=ev.reason)],
            events_path=outcome.events_path,
            state=outcome.state,
        )
    )
    printed = out.getvalue()
    assert "T-1 (units): parked, not landed" in printed
    assert "parked on quota" not in printed

