"""A proposed command parses against the real CLI, is offered only where it can work, and a
non-zero exit is reported as failed."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import typer.main
import yaml
from pm_runs import (
    POLICY,
    Harness,
    Project,
    gate_workflow,
    make_project,
    parking_exec,
    run_task,
    run_wave,
    wave_workflow,
)

from dopflow.cli import app
from dopflow.engine import ExecResult
from dopflow.ownership import run_lock
from dopflow.plugin import RoundEnded
from dopflow_pm import evidence
from dopflow_pm.config import PmConfig
from dopflow_pm.daemon import PmService
from dopflow_pm.evidence import ProposedAction


def _service(project: Project, tmp_path: Path, stage: int = 2) -> PmService:
    cfg = PmConfig(stage=stage, state_dir=tmp_path / "pm-state")
    return PmService(cfg, repo=project.repo, notify_fn=lambda _: None)


def _parses(argv: list[str]) -> None:
    """Parse `argv` as the `dop` CLI does, without running the command."""
    assert argv[0] == "dop"
    command = typer.main.get_command(app).commands[argv[1]]  # type: ignore[attr-defined]
    command.make_context(argv[1], list(argv[2:]))


def _proposed(service: PmService, run_id: str) -> dict[str, list[str]]:
    _, proposals = service.brief_run(run_id)
    for proposal in proposals:
        _parses(proposal.argv)
    return {p.proposal_id: p.argv for p in proposals}


def _parking(tmp_path: Path) -> tuple[Project, Path]:
    flag = tmp_path / "allow"
    workflow = gate_workflow(f"test -f {flag} || exit 75", park_on_exit=75)
    return make_project(tmp_path, workflow, "T-1"), flag


def test_a_parked_run_offers_resume_of_its_workflow_and_close(tmp_path: Path) -> None:
    project, _ = _parking(tmp_path)
    outcome = run_task(project, "T-1")

    proposed = _proposed(_service(project, tmp_path), outcome.run_id)

    assert set(proposed) == {f"resume-{outcome.run_id}", f"close-{outcome.run_id}"}
    resume = proposed[f"resume-{outcome.run_id}"]
    assert resume[:3] == ["dop", "resume", str(project.workflow.resolve())]
    assert str(project.runs_dir) in resume
    assert proposed[f"close-{outcome.run_id}"][:3] == ["dop", "close", outcome.run_id]


@pytest.mark.parametrize("command", ["true", "exit 3"])
def test_an_ended_run_offers_nothing(tmp_path: Path, command: str) -> None:
    project = make_project(tmp_path, gate_workflow(command), "T-1")
    outcome = run_task(project, "T-1")
    service = _service(project, tmp_path)

    text, proposals = service.brief_run(outcome.run_id)

    assert proposals == []
    assert "Go <proposal_id>" not in text
    assert f"dop report {outcome.run_id}" in text


@pytest.mark.usefixtures("offline_harness_clis")
def test_a_failed_wave_offers_resume_and_close_but_not_its_failed_unit(tmp_path: Path) -> None:
    workflow = wave_workflow()
    workflow["modules"]["merge"]["cmd"] = "merge"
    project = make_project(tmp_path, workflow, "T-1", "T-2")

    async def wave_merge_fails(cmd: str, cwd: Path, env: dict[str, str], **_: object) -> ExecResult:
        # the unit's own landing merges; the wave's land flow, on the wave lane, fails
        return ExecResult(1 if cmd == "merge" and cwd.name.startswith("wave-") else 0)

    outcome = run_wave(project, harness=Harness(fail={"T-2"}), exec_runner=wave_merge_fails)
    assert not outcome.ok and not outcome.parked
    assert {u.unit_id: u.landed for u in outcome.units} == {"T-1": True, "T-2": False}
    service = _service(project, tmp_path)

    proposed = _proposed(service, outcome.run_id)

    assert set(proposed) == {f"resume-{outcome.run_id}", f"close-{outcome.run_id}"}
    assert proposed[f"resume-{outcome.run_id}"][2] == str(project.workflow.resolve())

    event = RoundEnded(round_id=outcome.run_id, ok=False, units=["T-1", "T-2"])
    envelope = {"trigger": "wave_completed", "event": event.model_dump(mode="json")}
    # the wave's process still owns its run while it notifies
    with run_lock(project.runs_dir, outcome.run_id):
        briefing = service.handle_notifier_envelope(envelope)

    assert briefing and f"[resume-{outcome.run_id}]" in briefing and f"[close-{outcome.run_id}]" in briefing


def test_a_live_scheduler_withholds_resume(tmp_path: Path) -> None:
    project, _ = _parking(tmp_path)
    outcome = run_task(project, "T-1")
    (project.runs_dir / "scheduler.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "workflow": "pm-gate",
                "started_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
                "stopped_at": None,
                "units": {"T-9": {"status": "running", "run_id": "other"}},
            }
        ),
        encoding="utf-8",
    )

    proposed = _proposed(_service(project, tmp_path), outcome.run_id)

    assert set(proposed) == {f"close-{outcome.run_id}"}


def test_a_parked_unit_run_resumes_through_its_wave(tmp_path: Path) -> None:
    project = make_project(tmp_path, wave_workflow(), "T-1")
    outcome = run_wave(project, harness=Harness(limited={"T-1"}), exec_runner=parking_exec())
    unit_run = outcome.units[0].run_id
    service = _service(project, tmp_path)

    of_wave = _proposed(service, outcome.run_id)
    of_unit = _proposed(service, unit_run)

    assert of_wave[f"resume-{outcome.run_id}"][2] == str(project.workflow.resolve())
    assert of_unit[f"resume-{unit_run}"] == of_wave[f"resume-{outcome.run_id}"]


def _dop(project: Project, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "dopflow", *args], cwd=project.repo, capture_output=True, text=True, check=False
    )


@pytest.fixture
def _machine_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The policy of the machine the commands run on, whatever harnesses it has installed."""
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump(POLICY), encoding="utf-8")
    monkeypatch.setenv("DOP_POLICY", str(policy))


def _only_run(project: Project) -> str:
    return next(p.parent.name for p in project.runs_dir.glob("*/events.jsonl"))


@pytest.mark.usefixtures("offline_harness_clis")
@pytest.mark.usefixtures("_machine_policy")
def test_go_resume_continues_a_run_the_real_cli_parked(tmp_path: Path) -> None:
    project, flag = _parking(tmp_path)
    first = _dop(project, "run", "workflow.yaml", "--only", "T-1")
    run_id = _only_run(project)
    assert project.journal(run_id)[-1]["event"] == "node_waiting", first.stdout + first.stderr
    service = _service(project, tmp_path)
    service.brief_run(run_id)
    flag.touch()

    reply = service.handle_operator_message(f"Go resume-{run_id}", channel="slack:C1")

    assert reply.startswith(f"Executed `resume-{run_id}` (exit=0)."), reply
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        last = project.journal(run_id)[-1]
        if last["event"] in ("run_completed", "lane_release"):
            break
        time.sleep(0.2)
    assert [e for e in project.journal(run_id) if e["event"] == "run_completed" and e["ok"]]


@pytest.mark.usefixtures("_machine_policy")
def test_go_close_closes_a_run_the_real_cli_parked(tmp_path: Path) -> None:
    project, _ = _parking(tmp_path)
    _dop(project, "run", "workflow.yaml", "--only", "T-1")
    run_id = _only_run(project)
    service = _service(project, tmp_path)
    service.brief_run(run_id)

    reply = service.handle_operator_message(f"Go close-{run_id}", channel="slack:C1")

    assert reply.startswith(f"Executed `close-{run_id}` (exit=0)."), reply
    assert project.journal(run_id)[-1]["event"] == "run_closed"


def test_a_non_zero_exit_is_reported_as_failed(tmp_path: Path) -> None:
    project = make_project(tmp_path, gate_workflow("true"), "T-1")
    service = _service(project, tmp_path)
    service.gate.record_proposals(
        [ProposedAction(proposal_id="close-gone", label="Close", argv=["dop", "close", "gone"])]
    )

    reply = service.handle_operator_message("Go close-gone", channel="slack:C1")

    assert reply.startswith("Failed `close-gone` (exit=1)."), reply
    assert "no run gone" in reply


def test_a_proposal_recorded_while_a_command_runs_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project(tmp_path, gate_workflow("true"), "T-1")
    service = _service(project, tmp_path)
    other = _service(project, tmp_path)
    service.gate.record_proposals([ProposedAction(proposal_id="close-a", label="A", argv=["dop", "close", "a"])])

    def _run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        other.gate.record_proposals(
            [ProposedAction(proposal_id="close-b", label="B", argv=["dop", "close", "b"])]
        )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(evidence.subprocess, "run", _run)
    service.handle_operator_message("Go close-a", channel="slack:C1")

    assert [p.proposal_id for p in service.gate.list_proposals()] == ["close-b"]
