"""Remote runs an exec command reports in `DOP_EXEC_META_FILE`: what the node event journals and
what `dop report` counts as runner cost."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.engine.exec_meta import ExecReport, read_exec_report
from dopflow.journal import (
    EventJournal,
    NodeCancelledEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RemoteRun,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    UnitRunStartedEvent,
    format_event,
)
from dopflow.report import build_report, build_reports, render_report, render_reports
from dopflow.run_read import read_run
from dopflow.schema import load_workflow
from dopflow.status_rows import _attempts


def _entry(target: str = "gcp-spot", **fields: Any) -> dict[str, Any]:
    return {
        "run_id": "r-1",
        "target": target,
        "backend": "gcp",
        "cost_usd": 0.1,
        "duration_ms": 120_000,
        "command_ms": 90_000,
        "cpus": 8,
        "memory_gib": 32,
        "cost_source": "measured",
        **fields,
    }


def _workflow(tmp_path: Path, cmd: str, **module: Any) -> Any:
    path = tmp_path / "workflow.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "runners",
                "entry": "build",
                "modules": {"gate": {"type": "exec", "cmd": cmd, **module}},
                "flows": {"build": [{"use": "gate"}]},
            }
        ),
        encoding="utf-8",
    )
    return load_workflow(path)


def _run(tmp_path: Path, payload: str | dict[str, Any], *, then: str = "", **module: Any) -> EventJournal:
    """Run one exec node whose command leaves `payload` in its meta file, then runs `then`."""
    meta = tmp_path / "payload.json"
    meta.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    cmd = f'cp {shlex.quote(str(meta))} "$DOP_EXEC_META_FILE"' + (f"; {then}" if then else "")
    engine = StepEngine(_workflow(tmp_path, cmd, **module), runs_dir=tmp_path / "runs", workflow_dir=tmp_path)
    outcome = asyncio.run(engine.run(only_task="T-1"))
    return EventJournal(tmp_path / "runs" / outcome.run_id)


def _end(journal: EventJournal) -> NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent:
    (end,) = [
        e for e in journal.read_events() if isinstance(e, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent)
    ]
    return end


def _lines(journal: EventJournal) -> list[dict[str, Any]]:
    return [json.loads(line) for line in journal.events_path.read_text(encoding="utf-8").splitlines()]


# --- what the node event holds ---


def test_exec_event_holds_one_entry_per_reported_run(tmp_path: Path) -> None:
    runs = [_entry(run_id="a"), _entry("rwx", run_id="b", backend="rwx-cloud", cost_source="estimated")]
    journal = _run(tmp_path, {"cost_usd": 0.2, "runs": runs})

    end = _end(journal)
    assert isinstance(end, NodeCompletedEvent)
    assert end.cost_usd == 0.2
    assert end.runs is not None
    assert [r.model_dump() for r in end.runs] == runs


@pytest.mark.parametrize(("then", "kind"), [("exit 1", NodeFailedEvent), ("exit 3", NodeWaitingEvent)])
def test_failed_and_parked_exec_events_hold_the_runs(tmp_path: Path, then: str, kind: type) -> None:
    journal = _run(tmp_path, {"runs": [_entry()]}, then=then, park_on_exit=3)

    end = _end(journal)
    assert isinstance(end, kind)
    assert end.cost_usd == 0.1
    assert [r.target for r in end.runs or []] == ["gcp-spot"]


@pytest.mark.parametrize(
    "payload",
    [
        {"cost_usd": 0.0175},
        {"cost_usd": 0.0175, "backend": "gcp", "target": "gcp-ultra", "run_id": "x", "duration_ms": 5},
        {"cost_usd": 0.0175, "runs": []},
        {"cost_usd": 0.0175, "runs": "none"},
    ],
)
def test_a_file_without_a_list_gives_the_event_of_the_cost_alone(tmp_path: Path, payload: dict[str, Any]) -> None:
    journal = _run(tmp_path, payload)

    (line,) = [line for line in _lines(journal) if line["event"] == "node_completed"]
    assert line["cost_usd"] == 0.0175
    assert set(line) == {"ts", "event", "node_id", "task_id", "tokens", "cached_tokens", "cost_usd", "duration_ms", "denials", "outputs", "cmd", "exit_code"}


def test_without_cost_usd_the_total_is_the_sum_of_the_entries(tmp_path: Path) -> None:
    journal = _run(tmp_path, {"runs": [_entry(cost_usd=0.1), _entry(cost_usd=0.2, cost_source="estimated")]})

    assert _end(journal).cost_usd == 0.3


# --- what a report counts ---


def _mixed_runs() -> list[dict[str, Any]]:
    unstated = _entry("rwx", cost_usd=0.04, duration_ms=30_000)
    del unstated["cost_source"]
    return [
        _entry(cost_usd=0.1),
        _entry(cost_usd=0.02, duration_ms=60_000),
        _entry("rwx", cost_usd=0.3, duration_ms=150_000, backend="rwx-cloud", cost_source="estimated"),
        unstated,
        _entry("lab", cost_usd=0.5, duration_ms=6_000, backend="lab", cost_source="guessed"),
    ]


def test_runner_cost_is_split_per_target_and_estimates_stay_apart(tmp_path: Path) -> None:
    # 0.96 in the list, 1.0 as the file's total: the rest counts as measured and names no target
    report = build_report(_run(tmp_path, {"cost_usd": 1.0, "runs": _mixed_runs()}))

    assert (report["cost_usd"], report["cost_usd_estimated"]) == (0.2, 0.8)
    assert (report["agent_cost_usd"], report["agent_cost_usd_estimated"]) == (0, 0)
    runners = report["runners"]
    assert (runners["cost_usd"], runners["cost_usd_estimated"]) == (0.2, 0.8)
    assert (runners["runs"], runners["minutes"], runners["duration_ms"]) == (5, 6.1, 366_000)
    assert runners["untargeted"] == {"cost_usd": 0.04, "cost_usd_estimated": 0}
    assert {
        t: (v["backend"], v["runs"], v["minutes"], v["cost_usd"], v["cost_usd_estimated"])
        for t, v in runners["by_target"].items()
    } == {
        "gcp-spot": ("gcp", 2, 3.0, 0.12, 0),
        "lab": ("lab", 1, 0.1, 0, 0.5),
        "rwx": ("rwx-cloud", 2, 3.0, 0.04, 0.3),
    }
    task = report["tasks"][0]
    assert task["runners"] == runners
    assert task["cost_usd"]["nodes"] == {"build/gate": 0.2}
    assert task["cost_usd"]["estimated"] == {"build/gate": 0.8}

    text = render_report(report)
    assert text.splitlines()[0].count("$0.2000 + ~$0.8000 est.") == 1
    assert "agents $0.0000 · runners $0.2000 + ~$0.8000 est. · 5 remote runs · 6.1 min" in text
    assert "  gcp-spot: 2 runs · 3.0 min · $0.1200\n" in text
    assert "  lab: 1 run · 0.1 min · ~$0.5000 est.\n" in text
    assert "  rwx: 2 runs · 3.0 min · $0.0400 + ~$0.3000 est.\n" in text
    assert "  not split by target: $0.0400\n" in text


def test_a_total_below_the_list_is_not_exceeded(tmp_path: Path) -> None:
    report = build_report(
        _run(tmp_path, {"cost_usd": 0.25, "runs": [_entry(cost_usd=0.2), _entry(cost_usd=0.4, cost_source="estimated")]})
    )

    assert (report["cost_usd"], report["cost_usd_estimated"]) == (0, 0.25)


def test_status_and_log_split_the_estimate_as_the_report_does(tmp_path: Path) -> None:
    journal = _run(tmp_path, {"runs": [_entry(cost_usd=0.1), _entry(cost_usd=0.3, cost_source="estimated")]})

    assert journal.reconstruct().cost_text == "$0.1000 + ~$0.3000 est."
    assert "$0.1000 ~$0.3000 est." in format_event(_end(journal))


def test_an_entry_without_cost_or_duration_counts_as_unknown(tmp_path: Path) -> None:
    bare = {"target": "gcp-spot"}
    report = build_report(_run(tmp_path, {"runs": [bare, _entry(cost_usd=None, duration_ms=None)]}))

    figures = report["runners"]["by_target"]["gcp-spot"]
    assert (figures["runs"], figures["runs_without_cost"], figures["runs_without_duration"]) == (2, 2, 2)
    assert "gcp-spot: 2 runs (2 of unknown cost, 2 of unknown duration) · 0.0 min · $0.0000" in render_report(report)


def _journal_with_runner(runs_dir: Path, run_id: str, *, runs: list[dict[str, Any]] | None, cost: float) -> EventJournal:
    """An agent node of $2 and an exec gate of `cost`."""
    journal = EventJournal(runs_dir / run_id)
    journal.append(RunStartedEvent(run_id=run_id, workflow="w", entry="build", only_task="T-1"))
    journal.append(NodeStartedEvent(node_id="build/fix", flow="build", step_id="fix", node_type="agent", task_id="T-1"))
    journal.append(SessionBoundEvent(node_id="build/fix", task_id="T-1", session_id=f"s-{run_id}"))
    journal.append(NodeCompletedEvent(node_id="build/fix", task_id="T-1", cost_usd=2.0))
    journal.append(NodeStartedEvent(node_id="build/gate", flow="build", step_id="gate", node_type="exec", task_id="T-1"))
    end = {"event": "node_completed", "ts": "2026-12-30T00:00:00Z", "node_id": "build/gate", "task_id": "T-1"}
    end |= {"cost_usd": cost} | ({"runs": runs} if runs is not None else {})
    with journal.events_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(end) + "\n")
    journal.append(RunCompletedEvent(run_id=run_id, workflow="w", ok=True))
    return journal


def test_report_of_several_runs_sums_runners_in_the_total_row(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    journals = [
        _journal_with_runner(runs_dir, "20261230-0100-aaaa", runs=[_entry()], cost=0.1),
        _journal_with_runner(
            runs_dir, "20261230-0200-bbbb", runs=[_entry(cost_usd=0.3, cost_source="estimated")], cost=0.3
        ),
    ]

    many = build_reports(journals)
    total = many["total"]
    assert (total["cost_usd"], total["cost_usd_estimated"]) == (4.1, 0.3)
    assert (total["agent_cost_usd"], total["agent_cost_usd_estimated"]) == (4.0, 0)
    spot = total["runners"]["by_target"]["gcp-spot"]
    assert (spot["runs"], spot["minutes"], spot["cost_usd"], spot["cost_usd_estimated"]) == (2, 4.0, 0.1, 0.3)
    text = render_reports(many).split("Total · ", 1)[1]
    assert "agents $4.0000 · runners $0.1000 + ~$0.3000 est. · 2 remote runs · 4.0 min" in text
    assert "  gcp-spot: 2 runs · 4.0 min · $0.1000 + ~$0.3000 est." in text

    cli = CliRunner().invoke(
        app, ["report", "20261230-0100-aaaa", "20261230-0200-bbbb", "--json", "--runs-dir", str(runs_dir)]
    )
    assert cli.exit_code == 0, cli.output
    assert json.loads(cli.output)["total"]["runners"] == total["runners"]


def test_journal_without_runs_reads_unchanged(tmp_path: Path) -> None:
    journal = _journal_with_runner(tmp_path / "runs", "20261230-0100-aaaa", runs=None, cost=0.5)

    report = build_report(journal)

    assert (report["cost_usd"], report["cost_usd_estimated"]) == (2.5, 0)
    assert (report["agent_cost_usd"], report["runners"]["cost_usd"], report["runners"]["runs"]) == (2.0, 0.5, 0)
    assert report["runners"]["by_target"] == {}
    assert journal.reconstruct().cost_text == "$2.5000"
    assert "agents $2.0000 · runners $0.5000\n" in render_report(report)


def test_report_without_any_runner_names_none(tmp_path: Path) -> None:
    journal = _run(tmp_path, "")

    report = build_report(journal)

    assert report["runners"]["runs"] == 0
    assert not [line for line in render_report(report).splitlines() if line.startswith("agents ")]


# --- cancel ---


def _cancel_when(engine: StepEngine, ready: Path) -> None:
    async def drive() -> None:
        job = asyncio.ensure_future(engine.run(only_task="T-1"))
        async with asyncio.timeout(30):
            while not ready.exists():
                await asyncio.sleep(0.02)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job

    asyncio.run(drive())


@pytest.mark.parametrize("written", ["before the cancel", "on SIGTERM"])
def test_cancelled_exec_node_journals_what_its_command_had_reported(tmp_path: Path, written: str) -> None:
    ready = tmp_path / "ready"
    payload = {"cost_usd": 0.4, "runs": [_entry(cost_usd=0.4)]}
    program = tmp_path / "runner.py"
    program.write_text(
        "import os, signal, sys, time\n"
        "def report():\n"
        f"    open(os.environ['DOP_EXEC_META_FILE'], 'w').write({json.dumps(payload)!r})\n"
        "def stop(*_):\n"
        f"    {'report()' if written == 'on SIGTERM' else 'pass'}\n"
        "    sys.exit(79)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        f"{'report()' if written == 'before the cancel' else 'pass'}\n"
        f"open({str(ready)!r}, 'w').close()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    wf = _workflow(tmp_path, f"exec {shlex.quote(sys.executable)} {shlex.quote(str(program))}")
    runs_dir = tmp_path / "runs"

    _cancel_when(StepEngine(wf, runs_dir=runs_dir, workflow_dir=tmp_path), ready)

    (run_dir,) = runs_dir.iterdir()
    journal = EventJournal(run_dir)
    (cancelled,) = [e for e in journal.read_events() if isinstance(e, NodeCancelledEvent)]
    assert (cancelled.node_id, cancelled.task_id, cancelled.cost_usd) == ("build/gate", "T-1", 0.4)
    assert [r.target for r in cancelled.runs or []] == ["gcp-spot"]
    state = journal.reconstruct()
    assert state.total_cost_usd == 0.4
    record = state.record("build/gate", "T-1")
    assert record is not None and record.cost_usd == 0.4
    assert state.is_node_interrupted("build/gate", "T-1")  # a resume runs it again
    report = build_report(journal)
    assert (report["cost_usd"], report["runners"]["runs"]) == (0.4, 1)
    assert "build/gate cancelled · $0.4000 · 1 remote run" in format_event(cancelled)

    # the resumed attempt books what it reports on top, once
    ready.unlink()
    program.write_text(program.read_text(encoding="utf-8").replace("time.sleep(60)", "report()"), encoding="utf-8")
    outcome = asyncio.run(StepEngine(wf, runs_dir=runs_dir, workflow_dir=tmp_path).run(only_task="T-1"))
    assert outcome.ok and outcome.run_id == run_dir.name
    assert (build_report(journal)["cost_usd"], build_report(journal)["runners"]["runs"]) == (0.8, 2)


def test_cancelled_exec_node_that_reported_nothing_journals_nothing_more(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    wf = _workflow(tmp_path, f"touch {shlex.quote(str(ready))}; sleep 60")

    _cancel_when(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path), ready)

    (run_dir,) = (tmp_path / "runs").iterdir()
    assert not [e for e in EventJournal(run_dir).read_events() if isinstance(e, NodeCancelledEvent)]


# --- untrusted content ---


@pytest.mark.parametrize(
    "bad",
    [
        "not an object",
        None,
        {"cost_usd": 1},  # no target
        _entry(target=""),
        _entry(target=7),
        _entry(target="x" * 201),
        _entry(run_id="x" * 201),
        _entry(backend=["gcp"]),
        _entry(cost_usd=float("nan")),
        _entry(cost_usd=float("inf")),
        _entry(cost_usd=-1),
        _entry(cost_usd="1"),
        _entry(cost_usd=True),
        _entry(cost_usd=10**400),
        _entry(cost_usd=1e308),
        _entry(duration_ms=float("inf")),
        _entry(command_ms=-5),
        _entry(cpus="8"),
        _entry(memory_gib=float("nan")),
    ],
)
def test_a_bad_entry_is_left_out_and_the_node_goes_on(tmp_path: Path, bad: Any) -> None:
    journal = _run(tmp_path, {"runs": [bad, _entry("kept")]})

    end = _end(journal)
    assert isinstance(end, NodeCompletedEvent)
    assert [r.target for r in end.runs or []] == ["kept"]
    assert end.cost_usd == 0.1


@pytest.mark.parametrize(
    "payload",
    [
        "{",
        "[]",
        "\udcff",
        '{"cost_usd": NaN}',
        '{"cost_usd": 1e999}',
        '{"cost_usd": ' + "9" * 400 + "}",
        '{"cost_usd": ' + "9" * 10_000 + "}",
        "[" * 500_000,
        json.dumps({"cost_usd": 1.0, "pad": "x" * 1_000_000}),
    ],
    ids=["cut", "no-object", "no-utf8", "nan", "inf", "huge-int", "too-many-digits", "too-deep", "too-large"],
)
def test_an_unreadable_file_reports_nothing_and_the_node_goes_on(tmp_path: Path, payload: str) -> None:
    meta = tmp_path / "payload.json"
    meta.write_bytes(payload.encode("utf-8", "surrogateescape"))
    wf = _workflow(tmp_path, f'cp {shlex.quote(str(meta))} "$DOP_EXEC_META_FILE"')

    outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path).run(only_task="T-1"))

    end = _end(EventJournal(tmp_path / "runs" / outcome.run_id))
    assert isinstance(end, NodeCompletedEvent)
    assert (end.cost_usd, end.runs) == (None, None)


def test_the_number_of_entries_is_bounded(tmp_path: Path) -> None:
    journal = _run(tmp_path, {"cost_usd": 0.5, "runs": [_entry(cost_usd=0.001)] * 600})

    end = _end(journal)
    assert len(end.runs or []) == 500
    assert end.cost_usd == 0.5


def test_control_characters_in_names_reach_no_terminal(tmp_path: Path) -> None:
    hostile = "gcp\x1b]0;owned\x07\x9b2J\u202e\r\nspot\ud800"
    journal = _run(tmp_path, {"runs": [_entry(hostile, backend=hostile, run_id=hostile)]})

    end = _end(journal)
    assert isinstance(end, NodeCompletedEvent)
    (run,) = end.runs or []
    assert run.target.isprintable() and run.target.startswith("gcp\\x1b")
    assert (run.backend, run.run_id) == (run.target, run.target)
    report = build_report(journal)
    for shown in (render_report(report), json.dumps(report, ensure_ascii=False), journal.events_path.read_text()):
        assert not {"\x1b", "\x07", "\x9b", "\u202e", "\r"} & set(shown)


def test_a_journal_that_holds_control_characters_renders_them_escaped(tmp_path: Path) -> None:
    journal = _journal_with_runner(tmp_path / "runs", "20261230-0100-aaaa", runs=[_entry("a\x1b[2J\nb")], cost=0.1)

    text = render_report(build_report(journal))

    assert "\x1b" not in text
    assert "  a\\x1b[2J\\nb: 1 run" in text


def test_read_model_and_status_rows_show_the_split_and_a_cancelled_cost(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    run_id = "20261230-0100-aaaa"
    journal = EventJournal(runs_dir / run_id)
    journal.append(RunStartedEvent(run_id=run_id, workflow="w", entry="build", only_task="T-1"))
    runs = [RemoteRun(target="spot", cost_usd=0.3, cost_source="estimated")]
    for end in (NodeCompletedEvent, NodeCancelledEvent):
        step = "done" if end is NodeCompletedEvent else "cut"
        journal.append(
            NodeStartedEvent(node_id=f"build/{step}", flow="build", step_id=step, node_type="exec", task_id="T-1")
        )
        journal.append(end(node_id=f"build/{step}", task_id="T-1", cost_usd=0.5, runs=runs))

    read = {a.step_id: a for a in read_run(runs_dir, run_id).attempts}
    rows = {a.name: a for a in _attempts(journal.read_events())}

    for step in ("done", "cut"):
        assert (read[step].cost_usd, read[step].cost_usd_estimated) == (0.2, 0.3), step
        assert (rows[step].cost, rows[step].cost_estimated) == (0.2, 0.3), step


@pytest.mark.parametrize("left", ["mkfifo", "mkdir"])
def test_a_pipe_or_directory_in_the_files_place_reports_nothing(tmp_path: Path, left: str) -> None:
    wf = _workflow(tmp_path, f'{left} "$DOP_EXEC_META_FILE"')
    before = len(os.listdir("/proc/self/fd")) if Path("/proc/self/fd").is_dir() else 0

    outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path).run(only_task="T-1"))

    assert outcome.ok
    assert read_exec_report(tmp_path) == ExecReport()
    if before:
        assert len(os.listdir("/proc/self/fd")) <= before


def test_a_symlink_in_the_files_place_reports_nothing(tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"cost_usd": 1.0, "runs": [_entry()]}), encoding="utf-8")
    wf = _workflow(tmp_path, f'ln -s {shlex.quote(str(outside))} "$DOP_EXEC_META_FILE"')

    outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path).run(only_task="T-1"))

    end = _end(EventJournal(tmp_path / "runs" / outcome.run_id))
    assert (end.cost_usd, end.runs) == (None, None)


# --- an estimate stays an estimate ---


_ESTIMATE = {"cost_usd": 0.5, "cost_source": "estimated"}


@pytest.mark.parametrize(
    ("entries", "total"),
    [
        ([_entry(cost_usd=0.01, cost_source="estimated")] * 600, 6.0),
        ([_entry(**_ESTIMATE, backend="", run_id="")], 0.5),
        ([_entry(**_ESTIMATE, command_ms=-1)], 0.5),
        ([_entry(**_ESTIMATE, backend="x" * 201)], 0.5),
    ],
    ids=["over-the-cap", "empty-names", "negative-command-time", "long-name"],
)
def test_an_estimate_left_out_of_the_list_stays_an_estimate(tmp_path: Path, entries: list, total: float) -> None:
    journal = _run(tmp_path, {"cost_usd": total, "runs": entries})

    report = build_report(journal)

    assert (report["cost_usd"], report["cost_usd_estimated"]) == (0, total)
    assert (report["runners"]["cost_usd"], report["runners"]["cost_usd_estimated"]) == (0, total)
    assert journal.reconstruct().cost_text == f"~${total:.4f} est."
    text = render_report(report)
    assert f"~${total:.4f} est." in text.splitlines()[0]
    assert "$0.0000 + ~" not in text


def test_without_cost_usd_the_entries_over_the_cap_count_in_the_total(tmp_path: Path) -> None:
    runs = [_entry(cost_usd=0.001)] * 500 + [_entry(cost_usd=0.01, cost_source="estimated")] * 100

    report = build_report(_run(tmp_path, {"runs": runs}))

    assert (report["cost_usd"], report["cost_usd_estimated"], report["runners"]["runs"]) == (0.5, 1.0, 500)
    assert "  not split by target: ~$1.0000 est." in render_report(report)


def test_a_total_rounded_up_leaves_no_measured_part(tmp_path: Path) -> None:
    journal = _run(tmp_path, {"cost_usd": 0.1235, "runs": [_entry(cost_usd=0.123456, cost_source="estimated")]})

    report = build_report(journal)

    assert (report["cost_usd"], report["cost_usd_estimated"]) == (0, 0.1235)
    text = render_report(report)
    assert "~$0.1235 est." in text.splitlines()[0]
    assert "  cost ~$0.1235 est.\n" in text
    assert "$0.0000 + ~" not in text


# --- retries ---


_RETRY = {"codes": [75], "max": 3, "wait_seconds": 0}


@pytest.mark.parametrize("writes", ["its own call", "added to what the file holds"])
def test_every_call_of_a_retried_command_is_journaled(tmp_path: Path, writes: str) -> None:
    program = tmp_path / "runner.py"
    program.write_text(
        "import json, os, pathlib, sys\n"
        "calls = pathlib.Path('calls')\n"
        "n = len(calls.read_text()) + 1 if calls.exists() else 1\n"
        "calls.write_text('x' * n)\n"
        "meta = pathlib.Path(os.environ['DOP_EXEC_META_FILE'])\n"
        "old = json.loads(meta.read_text()) if meta.exists() else {}\n"
        f"old = old if {writes != 'its own call'} else {{}}\n"
        "run = {'target': 'spot', 'run_id': f'r{n}', 'cost_usd': n / 10}\n"
        "meta.write_text(json.dumps({'cost_usd': old.get('cost_usd', 0) + n / 10, 'runs': old.get('runs', []) + [run]}))\n"
        "sys.exit(75 if n < 3 else 0)\n",
        encoding="utf-8",
    )
    cmd = f"cd {shlex.quote(str(tmp_path))} && {shlex.quote(sys.executable)} runner.py"
    wf = _workflow(tmp_path, cmd, retry_on_exit=_RETRY)

    outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path).run(only_task="T-1"))

    end = _end(EventJournal(tmp_path / "runs" / outcome.run_id))
    assert isinstance(end, NodeCompletedEvent)
    assert [r.run_id for r in end.runs or []] == ["r1", "r2", "r3"]
    assert end.cost_usd == 0.6


def test_the_runs_of_all_retries_stay_within_the_cap(tmp_path: Path) -> None:
    payload = {"runs": [_entry(run_id=None, cost_usd=0.001, cost_source="estimated")] * 300}

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        Path(env["DOP_EXEC_META_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        return ExecResult(returncode=75)

    wf = _workflow(tmp_path, "gate", retry_on_exit={**_RETRY, "max": 1})
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, exec_runner=runner)
    outcome = asyncio.run(engine.run(only_task="T-1"))

    journal = EventJournal(tmp_path / "runs" / outcome.run_id)
    end = _end(journal)
    assert (len(end.runs or []), end.cost_usd) == (500, 0.6)
    assert journal.reconstruct().cost_text == "~$0.6000 est."


def test_a_retry_that_cannot_start_keeps_what_the_calls_reported(tmp_path: Path) -> None:
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        Path(env["DOP_EXEC_META_FILE"]).write_text(
            json.dumps({"runs": [_entry(run_id=f"r-{len(calls)}")]}), encoding="utf-8"
        )
        if len(calls) == 2:
            raise OSError("no room")
        return ExecResult(returncode=75)

    wf = _workflow(tmp_path, "gate", retry_on_exit=_RETRY)
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, exec_runner=runner)
    outcome = asyncio.run(engine.run(only_task="T-1"))

    end = _end(EventJournal(tmp_path / "runs" / outcome.run_id))
    assert isinstance(end, NodeFailedEvent)
    assert (end.cost_usd, len(end.runs or [])) == (0.2, 2)


def test_a_cancel_during_a_retry_journals_every_call(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        Path(env["DOP_EXEC_META_FILE"]).write_text(
            json.dumps({"runs": [_entry(run_id=f"r-{len(calls)}")]}), encoding="utf-8"
        )
        if len(calls) == 2:
            ready.touch()
            await asyncio.sleep(60)
        return ExecResult(returncode=75)

    wf = _workflow(tmp_path, "gate", retry_on_exit=_RETRY)
    _cancel_when(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, exec_runner=runner), ready)

    (run_dir,) = (tmp_path / "runs").iterdir()
    (cancelled,) = [e for e in EventJournal(run_dir).read_events() if isinstance(e, NodeCancelledEvent)]
    assert (cancelled.cost_usd, len(cancelled.runs or [])) == (0.2, 2)


def test_a_cancel_goes_on_when_the_journal_cannot_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ready = tmp_path / "ready"
    append = EventJournal.append
    refused: list[object] = []

    def full_disk(self: EventJournal, event: Any, **kwargs: Any) -> None:
        if isinstance(event, NodeCancelledEvent):
            refused.append(event)
            raise OSError("no space left")
        append(self, event, **kwargs)

    monkeypatch.setattr(EventJournal, "append", full_disk)
    cmd = f'echo \'{{"cost_usd": 1}}\' > "$DOP_EXEC_META_FILE"; touch {shlex.quote(str(ready))}; sleep 60'

    # asserts that the cancel is raised
    _cancel_when(StepEngine(_workflow(tmp_path, cmd), runs_dir=tmp_path / "runs", workflow_dir=tmp_path), ready)

    assert refused


def test_a_wave_report_shows_the_runners_under_its_sum(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    wave_id = "20261230-0100-aaaa"
    units = ["20261230-0101-bbbb", "20261230-0102-cccc"]
    wave = EventJournal(runs_dir / wave_id)
    wave.append(RunStartedEvent(run_id=wave_id, workflow="w", entry="wave", wave_units=["T-1", "T-2"]))
    for unit, run_id in zip(("T-1", "T-2"), units, strict=True):
        wave.append(UnitRunStartedEvent(node_id="wave/pool", unit=unit, run_id=run_id, lane=f"lane-{unit}"))
        _journal_with_runner(runs_dir, run_id, runs=[_entry()], cost=0.1)
    wave.append(RunCompletedEvent(run_id=wave_id, workflow="w", ok=True))

    lines = render_report(build_report(wave)).splitlines()

    at = next(i for i, line in enumerate(lines) if line.startswith("Wave sum · "))
    assert lines[at + 1] == "agents $4.0000 · runners $0.2000 · 2 remote runs · 4.0 min"
    assert lines[at + 2] == "  gcp-spot: 2 runs · 4.0 min · $0.2000"


def test_a_retry_reporting_the_same_run_id_counts_once(tmp_path: Path) -> None:
    calls = 0

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        nonlocal calls
        calls += 1
        runs = [_entry(run_id="r1", cost_usd=0.5)]
        if calls == 2:
            runs.append(_entry(run_id="r2", cost_usd=0.3))
        total = round(sum(r["cost_usd"] for r in runs), 6)
        Path(env["DOP_EXEC_META_FILE"]).write_text(json.dumps({"cost_usd": total, "runs": runs}), encoding="utf-8")
        return ExecResult(returncode=75 if calls == 1 else 0)

    wf = _workflow(tmp_path, "gate", retry_on_exit=_RETRY)
    outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, exec_runner=runner).run(only_task="T-1"))

    end = _end(EventJournal(tmp_path / "runs" / outcome.run_id))
    assert [r.run_id for r in end.runs or []] == ["r1", "r2"]
    assert end.cost_usd == 0.8


def test_retries_settle_each_calls_estimated_part_before_summing(tmp_path: Path) -> None:
    payloads = [
        {"cost_usd": 0.1235, "runs": [_entry(run_id=f"r{i}", cost_usd=0.123456, cost_source="estimated")]}
        for i in range(1, 4)
    ]
    calls = 0

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        nonlocal calls
        Path(env["DOP_EXEC_META_FILE"]).write_text(json.dumps(payloads[calls]), encoding="utf-8")
        calls += 1
        return ExecResult(returncode=75 if calls < 3 else 0)

    wf = _workflow(tmp_path, "gate", retry_on_exit=_RETRY)
    outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, exec_runner=runner).run(only_task="T-1"))
    report = build_report(EventJournal(tmp_path / "runs" / outcome.run_id))
    assert (report["cost_usd"], report["cost_usd_estimated"]) == (0, 0.3705)
    text = render_report(report)
    assert "~$0.3705 est." in text.splitlines()[0]
    assert "$0.0001 + ~" not in text


def test_a_retry_caps_each_calls_estimate_at_its_own_total(tmp_path: Path) -> None:
    payloads = [
        {"cost_usd": 0.25, "runs": [_entry(run_id="r1", cost_usd=0.4, cost_source="estimated")]},
        {"cost_usd": 1.0, "runs": [_entry("lab", run_id="r2", cost_usd=1.0)]},
    ]
    calls = 0

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        nonlocal calls
        Path(env["DOP_EXEC_META_FILE"]).write_text(json.dumps(payloads[calls]), encoding="utf-8")
        calls += 1
        return ExecResult(returncode=75 if calls == 1 else 0)

    wf = _workflow(tmp_path, "gate", retry_on_exit=_RETRY)
    outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, exec_runner=runner).run(only_task="T-1"))
    report = build_report(EventJournal(tmp_path / "runs" / outcome.run_id))
    assert (report["cost_usd"], report["cost_usd_estimated"]) == (1.0, 0.25)


def test_rounding_boundary_of_0_00005_counts_as_estimated(tmp_path: Path) -> None:
    report = build_report(_run(tmp_path, {"cost_usd": 0.0002, "runs": [_entry(cost_usd=0.00015, cost_source="estimated")]}))
    assert (report["cost_usd"], report["cost_usd_estimated"]) == (0, 0.0002)


@pytest.mark.parametrize("how", ["cancel", "nonzero", "missing-output", "oserror"])
def test_a_left_out_estimate_stays_an_estimate_across_node_end_kinds(tmp_path: Path, how: str) -> None:
    payload = {"cost_usd": 0.5, "runs": [_entry(cost_usd=0.5, cost_source="estimated", backend="")]}
    ready = tmp_path / "ready"

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        Path(env["DOP_EXEC_META_FILE"]).write_text(json.dumps(payload), encoding="utf-8")
        if how == "cancel":
            ready.touch()
            await asyncio.sleep(60)
        if how == "oserror":
            raise OSError("boom")
        return ExecResult(returncode=1 if how == "nonzero" else 0)

    wf = _workflow(tmp_path, "gate", **({"outputs": ["missing"]} if how == "missing-output" else {}))
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, exec_runner=runner)
    if how == "cancel":
        _cancel_when(engine, ready)
        (run_dir,) = (tmp_path / "runs").iterdir()
        journal = EventJournal(run_dir)
    else:
        outcome = asyncio.run(engine.run(only_task="T-1"))
        journal = EventJournal(tmp_path / "runs" / outcome.run_id)

    report = build_report(journal)
    assert (report["runners"]["cost_usd"], report["runners"]["cost_usd_estimated"]) == (0, 0.5)
