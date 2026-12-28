"""Briefings, evidence and heartbeat alerts read the journals, reports and notifier events of
real fake-harness runs."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pm_runs import (
    PARK_REASON,
    Harness,
    Project,
    agent_workflow,
    gate_workflow,
    make_project,
    parking_exec,
    run_task,
    run_wave,
    wave_workflow,
)

from dopflow.engine import ExecResult
from dopflow.journal import EventJournal, StepSilentEvent
from dopflow.ownership import run_lock
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow_pm.config import PmConfig
from dopflow_pm.daemon import PmDaemon, PmService
from dopflow_pm.evidence import collect_run_evidence
from dopflow_pm.notifier import PmNotifier


def _service(project: Project, tmp_path: Path, stage: int = 2) -> tuple[PmService, list[str]]:
    sent: list[str] = []
    cfg = PmConfig(stage=stage, state_dir=tmp_path / "pm-state")
    return PmService(cfg, repo=project.repo, notify_fn=sent.append), sent


def _spooling_notifier(tmp_path: Path) -> PmNotifier:
    """The `pm` notifier of a machine whose daemon is down: every event goes to the inbox."""
    state = tmp_path / "pm-state"
    return PmNotifier(socket_path=tmp_path / "no-daemon.sock", inbox_path=state / "inbox.jsonl")


# ------------------------------------------------------------------ evidence


def test_evidence_of_a_failed_gate_names_node_exit_code_and_exec_log(tmp_path: Path) -> None:
    project = make_project(tmp_path, gate_workflow("echo boom-marker; exit 3"), "T-1")
    outcome = run_task(project, "T-1")

    citation = collect_run_evidence(project.runs_dir, outcome.run_id)

    assert citation.status == "failed"
    assert citation.task_id == "T-1"
    assert citation.node == "build/gate"
    assert citation.exit_code == 3
    assert citation.error and "boom-marker" in citation.error
    assert citation.exec_tail and "boom-marker" in citation.exec_tail


def test_evidence_of_an_exhausted_review_loop_holds_its_findings(tmp_path: Path) -> None:
    finding = '{"file": "src/a.py", "line": 12, "severity": "high", "body": "off by one"}'
    review = f"""printf '```json\\n{{"review.findings": [{finding}]}}\\n```\\n'"""
    workflow = gate_workflow(review, outputs=["review.findings"])
    workflow["modules"]["fix"] = {"type": "exec", "cmd": "true"}
    workflow["flows"]["build"] = [
        {"use": "fix"},
        {"use": "gate", "on_findings": {"goto": "fix", "max": 1}},
    ]
    project = make_project(tmp_path, workflow, "T-1")
    outcome = run_task(project, "T-1")
    service, _ = _service(project, tmp_path)

    text, _ = service.brief_run(outcome.run_id)

    assert "node=`build/gate`" in text
    assert "[high] src/a.py:12 off by one" in text


@pytest.mark.usefixtures("offline_harness_clis")
def test_a_parked_task_briefing_carries_the_park_reason(tmp_path: Path) -> None:
    project = make_project(tmp_path, wave_workflow(), "T-1")
    notifier = _spooling_notifier(tmp_path)
    run_wave(project, notifiers=[notifier], exec_runner=parking_exec("T-1"))
    assert notifier.flush()
    service, sent = _service(project, tmp_path)

    PmDaemon(service).drain_inbox()

    escalation = next(m for m in sent if m.startswith("Escalation: `T-1`"))
    assert "node=`unit/check`" in escalation
    assert f"task.park=`{PARK_REASON}`" in escalation
    assert "product decision" in escalation
    assert "unknown-node" not in escalation


# ------------------------------------------------------------------ wave briefing


def test_a_wave_is_briefed_with_its_landed_failed_and_parked_units(tmp_path: Path) -> None:
    project = make_project(tmp_path, wave_workflow(), "T-1", "T-2", "T-3")
    notifier = _spooling_notifier(tmp_path)
    run_wave(
        project,
        harness=Harness(fail={"T-2"}),
        exec_runner=parking_exec("T-3"),
        notifiers=[notifier],
    )
    assert notifier.flush()
    service, sent = _service(project, tmp_path)

    PmDaemon(service).drain_inbox()

    briefing = next(m for m in sent if m.startswith("Wave briefing"))
    assert "1 landed, 1 failed, 1 parked" in briefing
    lines = {line.split("`")[1]: line for line in briefing.splitlines() if line.startswith("  - `")}
    assert "status=`landed`" in lines["T-1"]
    assert "status=`failed`" in lines["T-2"] and "implementing T-2 failed" in lines["T-2"]
    assert "status=`parked`" in lines["T-3"] and PARK_REASON in lines["T-3"]


# ------------------------------------------------------------------ parked runs


def _assert_parked_message_and_stall_alarm(
    service: PmService, sent: list[str], run_id: str, reason: str
) -> None:
    start = datetime.now(UTC)

    service.run_heartbeat(now=start)
    message = next(m for m in sent if m.startswith("Escalation") and run_id in m)
    assert reason in message
    assert f"Go resume-{run_id}" in message or f"[resume-{run_id}]" in message
    assert not [m for m in sent if m.startswith("Stall alert")]

    service.run_heartbeat(now=start + timedelta(minutes=121))
    stall = [m for m in sent if m.startswith("Stall alert (parked_stalled)") and run_id in m]
    assert len(stall) == 1
    assert "dop resume" in stall[0]

    count = len(sent)
    service.run_heartbeat(now=start + timedelta(minutes=130))
    assert len(sent) == count


def test_a_run_parked_through_park_on_exit_raises_a_message_and_the_stall_alarm(
    tmp_path: Path,
) -> None:
    project = make_project(
        tmp_path, gate_workflow("echo waiting-for-ci; exit 75", park_on_exit=75), "T-1"
    )
    outcome = run_task(project, "T-1")
    assert outcome.parked
    service, sent = _service(project, tmp_path)

    _assert_parked_message_and_stall_alarm(service, sent, outcome.run_id, "waiting-for-ci")


def test_a_run_parked_on_an_account_limit_raises_a_message_and_the_stall_alarm(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path, agent_workflow(), "T-1")
    outcome = run_task(project, "T-1", harness=Harness(limited={"T-1"}))
    assert outcome.parked and outcome.parked_account == "acct"
    service, sent = _service(project, tmp_path)

    _assert_parked_message_and_stall_alarm(service, sent, outcome.run_id, "limit")
    assert "transient infra/quota" in sent[0]


def test_a_wave_parked_on_an_account_limit_raises_a_message_and_the_stall_alarm(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path, wave_workflow(), "T-1")
    outcome = run_wave(project, harness=Harness(limited={"T-1"}), exec_runner=parking_exec())
    assert outcome.parked
    service, sent = _service(project, tmp_path)

    start = datetime.now(UTC)
    service.run_heartbeat(now=start)
    assert [m for m in sent if m.startswith("Escalation") and f"run_id=`{outcome.run_id}`" in m]
    service.run_heartbeat(now=start + timedelta(minutes=121))
    assert [m for m in sent if m.startswith("Stall alert (parked_stalled)") and outcome.run_id in m]


def test_a_finished_run_raises_nothing(tmp_path: Path) -> None:
    project = make_project(tmp_path, gate_workflow("true"), "T-1")
    assert run_task(project, "T-1").ok
    service, sent = _service(project, tmp_path)

    service.run_heartbeat(now=datetime.now(UTC) + timedelta(days=2))

    assert sent == []


def test_a_later_run_of_the_task_supersedes_its_parked_one(tmp_path: Path) -> None:
    flag = tmp_path / "allow"
    project = make_project(tmp_path, gate_workflow(f"test -f {flag} || exit 75", park_on_exit=75), "T-1")
    assert run_task(project, "T-1").parked
    flag.touch()
    assert run_task(project, "T-1").ok
    service, sent = _service(project, tmp_path)

    service.run_heartbeat(now=datetime.now(UTC) + timedelta(days=2))

    assert sent == []


def test_a_running_run_without_events_past_the_threshold_alerts_once(tmp_path: Path) -> None:
    project = make_project(
        tmp_path, gate_workflow("exit 75", park_on_exit=75), "T-1"
    )
    run_id = run_task(project, "T-1").run_id
    # a live scheduler runs it: `dop status` reports it running
    (project.runs_dir / "scheduler.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "workflow": "pm-gate",
                "started_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
                "stopped_at": None,
                "units": {"T-1": {"status": "running", "run_id": run_id}},
            }
        ),
        encoding="utf-8",
    )
    service, sent = _service(project, tmp_path)
    start = datetime.now(UTC)

    service.run_heartbeat(now=start + timedelta(minutes=5))
    assert sent == []
    service.run_heartbeat(now=start + timedelta(minutes=45))
    service.run_heartbeat(now=start + timedelta(minutes=55))

    assert len(sent) == 1
    assert sent[0].startswith(f"Stall alert (active_stalled): `run_id={run_id}` (`T-1`)")
    assert f"dop tail {run_id}" in sent[0]


@pytest.mark.parametrize(
    ("silent_after", "staleness"),
    [(20, 30), (30, 30), (45, 30), (20, 15)],
    ids=["below", "equal", "above", "below-short-threshold"],
)
def test_step_silent_neither_delays_nor_repeats_the_stall_alarm(
    tmp_path: Path, silent_after: int, staleness: int
) -> None:
    project = make_project(tmp_path, agent_workflow(), "T-1")
    sent: list[str] = []
    cfg = PmConfig(stage=2, state_dir=tmp_path / "pm-state", staleness_minutes=staleness)
    service = PmService(cfg, repo=project.repo, notify_fn=sent.append)
    alerted_at: list[int] = []

    class Hanging(Harness):
        async def _session(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
            assert req.log_path is not None
            run_id = req.log_path.parents[1].name
            journal = EventJournal(project.runs_dir / run_id)
            started = datetime.fromisoformat(project.journal(run_id)[-1]["ts"])
            beats = {5, staleness - 1, staleness, staleness + 1, silent_after, silent_after + 1}
            beats |= {silent_after + staleness + 1, 120}
            for minute in sorted(beats):
                now = started + timedelta(minutes=minute)
                if minute == silent_after:
                    journal.append(
                        StepSilentEvent(
                            ts=now.isoformat(),
                            node_id="build/impl",
                            step_id="impl",
                            task_id="T-1",
                            attempt=1,
                            last_write=started.isoformat(),
                            log_path="logs/impl.log",
                            after_min=silent_after,
                        )
                    )
                before = len(sent)
                service.run_heartbeat(now=now)
                alerted_at.extend([minute] * (len(sent) - before))
            return SessionResult(ok=True, session_id="s-T-1", text="done")

    outcome = run_task(project, "T-1", harness=Hanging())

    assert outcome.ok

    assert alerted_at == [staleness], sent
    assert sent[0].startswith("Stall alert (active_stalled)")
    assert "last event `node_started`" in sent[0]


def test_a_run_a_live_process_owns_is_neither_announced_as_parked_nor_offered_commands(
    tmp_path: Path,
) -> None:
    project = make_project(tmp_path, gate_workflow("exit 75", park_on_exit=75), "T-1")
    run_id = run_task(project, "T-1").run_id
    service, sent = _service(project, tmp_path)
    start = datetime.now(UTC)

    with run_lock(project.runs_dir, run_id):  # a `dop run` of one task writes no scheduler.json
        service.run_heartbeat(now=start)
        assert sent == []
        service.run_heartbeat(now=start + timedelta(minutes=45))
        _, proposals = service.brief_run(run_id)

    assert len(sent) == 1 and sent[0].startswith("Stall alert (active_stalled)")
    assert proposals == []


def test_a_live_wave_stalled_outside_its_pools_alerts_once(tmp_path: Path) -> None:
    workflow = wave_workflow()
    workflow["modules"]["merge"]["cmd"] = "merge"
    project = make_project(tmp_path, workflow, "T-1")
    service, sent = _service(project, tmp_path)

    async def beats_while_merging(cmd: str, cwd: Path, env: dict[str, str], **_: object) -> ExecResult:
        # the wave's own landing, not a unit's: it holds its run lock and has no unit running
        if cmd == "merge" and env["DOP_LANE"].startswith("wave-"):
            start = datetime.now(UTC)
            service.run_heartbeat(now=start + timedelta(minutes=5))
            assert sent == []
            service.run_heartbeat(now=start + timedelta(minutes=45))
            service.run_heartbeat(now=start + timedelta(minutes=55))
        return ExecResult(0)

    outcome = run_wave(project, exec_runner=beats_while_merging)

    assert outcome.ok
    assert len(sent) == 1, sent
    assert sent[0].startswith(f"Stall alert (active_stalled): `run_id={outcome.run_id}`")
