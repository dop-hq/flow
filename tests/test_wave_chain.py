"""`dop status` of a wave: the chain of its pools and own steps, and the row of a step outside a pool."""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

from rich.console import Console

from dopflow.journal import (
    ConfigChange,
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    PoolEndedEvent,
    PoolStartedEvent,
    ResumeConfigChangedEvent,
    RunStartedEvent,
    UnitRunEndedEvent,
    UnitRunStartedEvent,
)
from dopflow.scheduler import render_status, status_json
from dopflow.status_view import render_wave
from dopflow.wave_view import build_wave_view

TS = "2026-12-15T20:56:00Z"
WAVE = "20261215-2056-wave"


def _node(step: str, attempt: int = 1, **kw: object) -> NodeStartedEvent:
    return NodeStartedEvent(
        ts=TS, node_id=step, flow="wave", step_id=step, node_type="exec", attempt=attempt, **kw  # type: ignore[arg-type]
    )


def _wave(runs_dir: Path) -> EventJournal:
    j = EventJournal(runs_dir / WAVE)
    j.append(RunStartedEvent(ts=TS, run_id=WAVE, workflow="project-build", entry="wave", wave_units=["T-1", "T-2"]))
    j.append(PoolStartedEvent(ts=TS, node_id="build-lanes", units=["T-1", "T-2"], items="x"))
    for u in ("T-1", "T-2"):
        j.append(UnitRunStartedEvent(ts=TS, node_id="build-lanes", unit=u, run_id=f"r-{u}", lane=f"lane-{u}"))
        j.append(
            UnitRunEndedEvent(
                ts=TS, node_id="build-lanes", unit=u, run_id=f"r-{u}", landed=u == "T-1",
                status="ok" if u == "T-1" else "failed",
            )
        )
    j.append(PoolEndedEvent(ts=TS, node_id="build-lanes", landed=["T-1"], not_landed=["T-2"]))
    j.append(_node("wave-repair", 1))
    j.append(NodeCompletedEvent(ts=TS, node_id="wave-repair", duration_ms=1000))
    j.append(_node("wave-repair", 2))
    j.append(NodeCompletedEvent(ts=TS, node_id="wave-repair", duration_ms=1000))
    j.append(_node("verify-after-lanes", 1))
    return j


def _text(renderable: object) -> str:
    buf = StringIO()
    Console(file=buf, width=200, color_system=None).print(renderable)
    return buf.getvalue()


def test_wave_view_holds_the_chain(tmp_path: Path) -> None:
    view = build_wave_view(tmp_path, _wave(tmp_path), live=True)
    assert [(s["node_id"], s["kind"], s["status"]) for s in view["steps"]] == [
        ("build-lanes", "pool", "failed"),
        ("wave-repair", "step", "ok"),
        ("verify-after-lanes", "step", "running"),
    ]
    assert (view["steps"][0]["landed"], view["steps"][0]["total"]) == (1, 2)
    out = _text(render_wave(view))
    assert "build-lanes ✗ 1/2 → wave-repair#2✓ → verify-after-lanes#1●" in out


def test_long_chain_is_trimmed_at_its_start(tmp_path: Path) -> None:
    j = _wave(tmp_path)
    for i in range(8):
        j.append(_node(f"s{i}"))
        j.append(NodeCompletedEvent(ts=TS, node_id=f"s{i}", duration_ms=1))
    out = _text(render_wave(build_wave_view(tmp_path, j)))
    head = "\n".join(out.splitlines()[:2])
    assert "… → " in head and "build-lanes" not in head and "s7✓" in head


def test_wave_row_events_totals_and_json(tmp_path: Path) -> None:
    _wave(tmp_path)
    state = {"pid": os.getpid(), "workflow": "project-build", "started_at": TS, "wave": WAVE, "lanes": 3, "units": {}}
    out = _text(render_status(tmp_path, state, now=1_800_000_000.0))
    assert "Active Lanes" in out
    assert "wave  verify-after-lanes" in out
    assert "run 20261215-2056-wave" in out
    assert "wave       wave-repair ✓" in out  # recent events list the wave run's node events

    steps = status_json(tmp_path)["wave"]["steps"]
    assert steps[-1]["node_id"] == "verify-after-lanes"


def test_chain_keeps_a_repair_call_and_the_rerun_in_journal_order(tmp_path: Path) -> None:
    j = EventJournal(tmp_path / WAVE)
    j.append(RunStartedEvent(ts=TS, run_id=WAVE, workflow="w", entry="wave", wave_units=["T-1"]))
    j.append(PoolStartedEvent(ts=TS, node_id="lanes", units=["T-1"], items="x"))
    j.append(PoolEndedEvent(ts=TS, node_id="lanes", landed=[], not_landed=["T-1"]))
    j.append(_node("lanes-verify"))
    j.append(NodeFailedEvent(ts=TS, node_id="lanes-verify", error="red"))
    j.append(_node("lanes-verify__verify-repair"))
    j.append(NodeCompletedEvent(ts=TS, node_id="lanes-verify__verify-repair", duration_ms=1))
    j.append(_node("lanes-verify", 2))
    j.append(NodeCompletedEvent(ts=TS, node_id="lanes-verify", duration_ms=1))
    j.append(_node("final-verify"))
    view = build_wave_view(tmp_path, j)
    assert [(s["node_id"], s["attempt"], s["status"]) for s in view["steps"] if s["kind"] == "step"] == [
        ("lanes-verify", 1, "failed"),
        ("lanes-verify__verify-repair", 1, "ok"),
        ("lanes-verify", 2, "ok"),
        ("final-verify", 1, "running"),
    ]


def _status(runs: Path, **kw: object) -> str:
    state = {"pid": os.getpid(), "workflow": "w", "started_at": TS, "wave": WAVE, "lanes": 3, "units": {}}
    return _text(render_status(runs, state, now=1_800_000_000.0, **kw))  # type: ignore[arg-type]


def _agent_wave(tmp_path: Path) -> EventJournal:
    j = EventJournal(tmp_path / WAVE)
    j.append(RunStartedEvent(ts=TS, run_id=WAVE, workflow="w", entry="wave", wave_units=[]))
    j.append(_node("done-step"))
    j.append(NodeCompletedEvent(ts=TS, node_id="done-step", duration_ms=1, cost_usd=1.2345, tokens=2000))
    j.append(
        NodeStartedEvent(
            ts=TS, node_id="review", flow="wave", step_id="review", node_type="agent",
            harness="claude", model="opus", account="acc1", log_path="review.jsonl",
        )
    )
    return j


def test_wave_row_of_an_agent_step_shows_runner_account_tail_and_totals(tmp_path: Path) -> None:
    _agent_wave(tmp_path)
    logs = tmp_path / WAVE / "logs"
    logs.mkdir()
    (logs / "review.jsonl").write_text("first\nlast line here\n", encoding="utf-8")
    out = _status(tmp_path, decoder_for=lambda _h: (lambda raw: raw))
    row = next(ln for ln in out.splitlines() if ln.startswith("wave  review"))
    assert "claude:opus (acc1)" in row and "step " in row
    assert "› last line here" in out
    assert "cost $1.2345" in out  # header totals include the wave run's own steps
    assert "2k tok" in out or "2.0k tok" in out


def test_wave_row_of_a_waiting_step_shows_the_reason_without_units(tmp_path: Path) -> None:
    j = _agent_wave(tmp_path)
    j.append(NodeWaitingEvent(ts=TS, node_id="review", reason="account acc1 at limit"))
    out = _status(tmp_path)
    row = next(ln for ln in out.splitlines() if ln.startswith("wave  review"))
    assert "waiting: account acc1 at limit" in row


def test_wave_row_shows_only_the_latest_resume_change_on_one_line(tmp_path: Path) -> None:
    j = _agent_wave(tmp_path)
    for old, new in (("0.8", "0.9"), ("1.0", "1.1")):
        j.append(
            ResumeConfigChangedEvent(
                ts=TS, run_id=WAVE, changes=[ConfigChange(item="dopflow_version", old=old, new=new)]
            )
        )
    lines = _status(tmp_path).splitlines()
    assert sum("dopflow" in ln and "→" in ln for ln in lines) == 1
    assert any("dopflow 1.0 → 1.1" in ln for ln in lines)
    assert not any("0.8" in ln for ln in lines)
