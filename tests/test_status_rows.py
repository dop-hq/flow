"""`dop status --json` as a console reads it: rows, summary and account lines of a wave that a real
wave run writes with fakes, and `--watch`, which prints the document again when it changes."""

from __future__ import annotations

import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from test_wave import Execs, FakeHarness, _data, _engine, _policy, _tasks, _wave
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult
from dopflow.journal import NodeRecord, RunState
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import WorkflowSpec
from dopflow.status_rows import StatusReader, _StepTimes, status_document, watch_status

BOUND_S = 60.0  # how long a test waits for a process before it fails; far beyond what a loaded machine takes

pytestmark = pytest.mark.usefixtures("pool_order")

TONES = {"good", "bad", "warn", "live", "dim"}
ROW_KEYS = {
    "id", "title", "tasks", "status", "tone", "run_id", "lane", "worktree", "step", "attempt", "runner",
    "started", "step_started", "ended", "last_activity", "cost_usd", "cost_usd_estimated", "place", "note",
    "detail", "accounts",
}  # fmt: skip


class Looking(FakeHarness):
    """Sessions that call `look` for the tasks it names while they run."""

    def __init__(self, looks: dict[str, Callable[[SessionRequest], None]], *, fail: set[str] | None = None) -> None:
        super().__init__(fail=fail, delay=0)
        self.looks = looks

    async def _run_session(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if look := self.looks.get(req.env["DOP_TASK_ID"]):
            look(req)
        return await super()._run_session(req, on_event)


def _serial(**over: Any) -> dict[str, Any]:
    """The wave workflow with one unit at a time."""
    data = _data(**over)
    next(s for s in data["flows"]["build"] if s.get("type") == "pool")["concurrency"] = 1
    return data


def _rows(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in doc["rows"]}


def _text(lines: Any) -> str:
    """The text of detail lines as yard-tui joins them."""

    def one(line: Any) -> str:
        if isinstance(line, list):
            return "".join(one(part) for part in line)
        return str(line["text"]) if isinstance(line, dict) else str(line)

    return "\n".join(one(line) for line in lines)


def _json(runs: Path, *flags: str) -> Any:
    res = CliRunner().invoke(app, ["status", "--json", *flags, "--runs-dir", str(runs)])
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


@pytest.fixture
def mixed(tmp_path: Path) -> dict[str, Any]:
    """A wave of four units, seen while the third runs: T-1 failed, T-2 landed, T-4 waits."""
    runs = tmp_path / "runs"
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "title": "Breaks\x1b[31m red"},
        {"id": "T-2", "title": "Lands"},
        {"id": "T-3", "title": "Runs"},
        {"id": "T-4", "title": "Waits"},
    )
    seen: dict[str, Any] = {"runs": runs}

    def look(req: SessionRequest) -> None:
        seen["doc"] = _json(runs)
        seen["context"] = _json(runs, "--context")

    router = PolicyRouter(_policy())
    router.report_rate("acct", RateWindow(five_hour_util=0.25, seven_day_util=0.5))
    wf = WorkflowSpec.model_validate(_serial())
    outcome = _wave(_engine(wf, tmp_path, tasks, Looking({"T-3": look}, fail={"T-1"}), Execs(), router=router))
    seen["wave"] = outcome.events_path.parent.name
    return seen


def test_a_live_wave_has_its_titles_its_waiting_units_and_runs(mixed: dict[str, Any]) -> None:
    doc = mixed["doc"]
    titles = {u["id"]: u["title"] for u in doc["units"]}
    assert titles == {"T-1": "Breaks red", "T-2": "Lands", "T-3": "Runs"}
    assert [(w["id"], w["title"]) for w in doc["waiting"]] == [("T-4", "Waits")] and doc["waiting"][0]["reason"]
    assert doc["wave"]["live"] is True and doc["wave"]["status"] == "running"
    assert "1 waiting" in mixed["context"]["next"]
    assert "waiting (1)" in [s["name"] for s in mixed["context"]["stages"]]


def test_rows_hold_each_unit_once_with_what_needs_a_person_first(mixed: dict[str, Any]) -> None:
    rows = mixed["doc"]["rows"]
    assert [(r["id"], r["status"], r["tone"]) for r in rows] == [
        ("T-1", "failed", "bad"),
        ("T-3", "running", "live"),
        ("T-4", "waiting", "dim"),
        ("T-2", "ok", "good"),
    ]
    assert all(set(r) == ROW_KEYS and r["tone"] in TONES for r in rows)


def test_a_running_row_names_its_step_its_runner_and_its_times(mixed: dict[str, Any]) -> None:
    row = _rows(mixed["doc"])["T-3"]
    assert (row["title"], row["step"], row["attempt"], row["tasks"]) == ("Runs", "impl", 1, ["T-3"])
    assert row["runner"].startswith("claude") and "acct" in row["runner"]
    assert (row["lane"], row["worktree"]) == ("lane-T-3", "lane-T-3")
    assert (mixed["runs"] / row["run_id"] / "events.jsonl").is_file()
    assert 0 < row["started"] <= row["step_started"] <= time.time() and row["ended"] is None
    assert "impl" in _text(row["detail"])


def test_a_waiting_row_has_its_place_and_a_failed_one_its_error(mixed: dict[str, Any]) -> None:
    rows = _rows(mixed["doc"])
    assert rows["T-4"]["place"] == 1 and rows["T-4"]["run_id"] is None and rows["T-4"]["note"]
    assert "impl of T-1 failed" in _text(rows["T-1"]["detail"]) and "impl of T-1 failed" in rows["T-1"]["note"]
    text = _text(rows["T-1"]["detail"])
    assert "✗ impl" in text and text.count("impl of T-1 failed") == 1  # not said again in the history
    assert rows["T-1"]["ended"] >= rows["T-1"]["started"]
    assert "\x1b" not in json.dumps(mixed["doc"], ensure_ascii=False) and "\\u001b" not in json.dumps(mixed["doc"])


def test_the_summary_names_progress_lanes_and_accounts(mixed: dict[str, Any]) -> None:
    text = "\n".join(mixed["doc"]["summary"])
    assert "wave-demo" in text and "1/4 landed" in text and "1 of 1 lane" in text
    assert "acct" in text and "5h 25%" in text and "7d 50%" in text


def test_every_row_carries_the_account_lines_of_the_side_panel(mixed: dict[str, Any]) -> None:
    for row in mixed["doc"]["rows"]:
        text = _text(row["accounts"])
        assert "acct" in text and "1/5" in text  # sessions in use of the limit
        assert "25/92%" in text and "50/92%" in text and "█" in text
        assert "tokens" in text


def test_the_latest_wave_keeps_its_rows_after_its_end(mixed: dict[str, Any]) -> None:
    doc = status_document(mixed["runs"])
    assert doc["live"] is False and doc["wave"]["run_id"] == mixed["wave"]
    assert (doc["rows"][0]["id"], doc["rows"][0]["status"]) == ("T-1", "failed")
    assert {r["id"] for r in doc["rows"] if r["status"] == "ok"} == {"T-2", "T-3", "T-4"}
    assert {r["worktree"] for r in doc["rows"]} == {f"lane-T-{n}" for n in range(1, 5)}
    assert _rows(doc)["T-4"]["title"] == "Waits"


def test_a_blocked_account_shows_its_reason_and_reset(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    router = PolicyRouter(_policy())
    resets = int(time.time()) + 3600

    def look(req: SessionRequest) -> None:
        router.report_rate("acct", RateWindow(five_hour_util=1.0, five_hour_resets_at=resets))
        engine._wave_state.write()  # type: ignore[union-attr]
        seen["doc"] = status_document(tmp_path / "runs")

    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    engine = _engine(
        WorkflowSpec.model_validate(_serial()), tmp_path, tasks, Looking({"T-1": look}), Execs(), router=router
    )
    _wave(engine)
    assert "acct blocked until " in "\n".join(seen["doc"]["summary"])
    assert "blocked" in _text(seen["doc"]["rows"][0]["accounts"])


def test_a_wave_step_outside_a_pool_has_a_row_while_it_runs_and_when_it_failed(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    seen: dict[str, Any] = {}

    class Finish(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("finish"):
                seen["doc"] = status_document(runs)
                return ExecResult(1, stderr="red")
            return await super().__call__(cmd, cwd, env, **kw)

    outcome = _wave(
        _engine(
            WorkflowSpec.model_validate(_serial()), tmp_path, _tasks(tmp_path / "t.yaml", {"id": "T-1"}),
            FakeHarness(), Finish(),
        )
    )  # fmt: skip
    wave = _rows(seen["doc"])["wave"]
    assert (wave["status"], wave["tone"], wave["step"], wave["runner"]) == ("running", "live", "finish", None)
    assert wave["run_id"] == outcome.events_path.parent.name
    assert [r["id"] for r in seen["doc"]["rows"]] == ["wave", "T-1"]
    after = status_document(runs)["rows"][0]
    assert (after["id"], after["status"], after["tone"]) == ("wave", "failed", "bad")


def test_a_parked_unit_shows_its_reason(tmp_path: Path) -> None:
    class Park(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("commit T-1"):
                return ExecResult(0, stdout=json.dumps({"task.park": {"reason": "which API?", "kind": "question"}}))
            return await super().__call__(cmd, cwd, env, **kw)

    data = _serial()
    data["modules"]["commit"]["outputs"] = ["task.park"]
    data["tasks"]["transitions"]["parked"] = {"to": "blocked"}
    _wave(
        _engine(
            WorkflowSpec.model_validate(data), tmp_path, _tasks(tmp_path / "t.yaml", {"id": "T-1"}),
            FakeHarness(), Park(),
        )
    )  # fmt: skip
    row = _rows(status_document(tmp_path / "runs"))["T-1"]
    assert (row["status"], row["tone"]) == ("parked", "warn")
    assert "which API?" in row["note"] and "which API?" in _text(row["detail"])


def test_a_unit_of_several_tasks_names_them_and_the_folder_of_its_lane(tmp_path: Path) -> None:
    from dopflow.testing import FakeWorkspaceProvider

    class Folders(FakeWorkspaceProvider):
        def lane_path(self, lane: str) -> Path:
            return super().lane_path(lane.replace(":", "-"))

    data = _serial(units={"by": "label", "label_prefix": "unit:"})
    tasks = _tasks(
        tmp_path / "t.yaml",
        {"id": "T-1", "title": "First", "labels": ["unit:head"]},
        {"id": "T-2", "title": "Second", "labels": ["unit:head"]},
    )
    _wave(
        _engine(
            WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), Execs(),
            workspace=Folders(tmp_path / "lanes", shared=False),
        )
    )  # fmt: skip
    (row,) = status_document(tmp_path / "runs")["rows"]
    assert (row["id"], row["title"], row["tasks"]) == ("unit:head", "First (+1)", ["T-1", "T-2"])
    assert (row["lane"], row["worktree"]) == ("lane-unit:head", "lane-unit-head")
    assert "Second" in _text(row["detail"])


def test_a_step_names_its_round_and_a_retry_after_an_error_is_none(tmp_path: Path) -> None:
    """`review` finds something twice, so it runs three rounds; `gate` ends with a retry code once."""
    runs = tmp_path / "runs"
    steps: list[tuple[str, str]] = []
    data = _serial()
    data["modules"]["review"] = {
        "type": "agent", "requires": "llm(task)", "prompt": "Review {{task.id}}", "outputs": ["review.findings"],
    }  # fmt: skip
    data["modules"]["gate"] = {
        "type": "exec", "cmd": "gate {{task.id}}", "retry_on_exit": {"codes": [75], "wait_seconds": 0, "max": 2},
    }  # fmt: skip
    data["flows"]["unit"] = [
        {"use": "impl"},
        {"use": "gate"},
        {"use": "review", "on_findings": {"goto": "impl", "max": 5}},
        {"use": "commit"},
    ]
    left = [2]

    def look(req: SessionRequest) -> None:
        if req.prompt.startswith("Review"):
            findings = [{"severity": "high", "body": "broken"}] if left[0] else []
            left[0] -= 1
            (Path(req.env["DOP_OUTPUT_DIR"]) / "review.findings.json").write_text(json.dumps(findings), encoding="utf-8")
        steps.append(("agent", status_document(runs)["rows"][0]["step"]))

    gates = [0]

    class Gate(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("gate"):
                gates[0] += 1
                steps.append(("exec", status_document(runs)["rows"][0]["step"]))
                if gates[0] == 1:
                    return ExecResult(75, stderr="busy")
            return await super().__call__(cmd, cwd, env, **kw)

    outcome = _wave(
        _engine(
            WorkflowSpec.model_validate(data), tmp_path, _tasks(tmp_path / "t.yaml", {"id": "T-1"}),
            Looking({"T-1": look}), Gate(),
        )
    )  # fmt: skip
    assert outcome.ok, outcome.error
    assert [s for _, s in steps] == [
        "impl", "gate", "gate", "review",
        "impl ↻2", "gate ↻2", "review ↻2",
        "impl ↻3", "gate ↻3", "review ↻3",
    ]  # fmt: skip


def test_the_detail_lists_every_step_of_the_run_the_latest_first(tmp_path: Path) -> None:
    """Twelve rounds of a review loop behind a gate: nothing is left out."""
    runs = tmp_path / "runs"
    data = _serial()
    data["modules"]["review"] = {
        "type": "agent", "requires": "llm(task)", "prompt": "Review {{task.id}}", "outputs": ["review.findings"],
    }  # fmt: skip
    data["modules"]["gate"] = {"type": "exec", "cmd": "gate {{task.id}}"}
    data["flows"]["unit"] = [{"use": "gate"}, {"use": "impl"}, {"use": "review", "on_findings": {"goto": "impl", "max": 20}}]
    left = [11]

    def look(req: SessionRequest) -> None:
        if req.prompt.startswith("Review"):
            findings = [{"severity": "high", "body": "broken"}] * 2 if left[0] else []
            left[0] -= 1
            (Path(req.env["DOP_OUTPUT_DIR"]) / "review.findings.json").write_text(json.dumps(findings), encoding="utf-8")

    tasks = _tasks(tmp_path / "t.yaml", {"id": "T-1"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, Looking({"T-1": look}), Execs()))
    assert outcome.ok, outcome.error
    (row,) = status_document(runs)["rows"]
    history = _text(row["detail"]).split("\n\n")[-1].splitlines()
    names = [re.split(r"\s{2,}", line)[0] for line in history]
    rounds = [f"{step} ↻{n}" if n > 1 else step for n in range(12, 0, -1) for step in ("review", "impl")]
    assert [n.split(" ", 1)[1] for n in names] == ["merge", *rounds, "gate"]
    assert history[1].startswith("✓ review ↻12") and history[1].endswith("clean")
    assert history[3].endswith("2 findings")


def test_the_history_shows_what_each_step_cost_who_did_it_and_what_it_came_to(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    data = _serial()
    data["modules"]["review"] = {
        "type": "agent", "requires": "llm(task)", "prompt": "Review {{task.id}}",
        "outputs": ["review.findings", "review.verdict"],
    }  # fmt: skip
    data["modules"]["gate"] = {"type": "exec", "cmd": "gate {{task.id}}", "outputs": ["gate.findings"]}
    data["flows"]["unit"] = [
        {"use": "impl"},
        {"use": "gate", "on_findings": {"goto": "impl", "max": 1}},
        {"use": "review"},
        {"use": "commit"},
    ]
    now = time.time()
    live: list[dict[str, Any]] = []

    def look(req: SessionRequest) -> None:
        live.append(status_document(runs, now=now)["rows"][0])
        assert status_document(runs, now=now + 40)["rows"][0]["detail"] == live[-1]["detail"]  # it names no age
        if req.prompt.startswith("Review"):
            out = Path(req.env["DOP_OUTPUT_DIR"])
            (out / "review.findings.json").write_text("[]", encoding="utf-8")
            (out / "review.verdict.json").write_text('"pass"', encoding="utf-8")

    class Paid(Looking):
        async def _run_session(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
            result = await super()._run_session(req, on_event)
            result.cost_usd = 0.25
            return result

    gates = [0]

    class Gate(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("gate"):
                gates[0] += 1
                found = [{"severity": "high", "body": "red"}] if gates[0] == 1 else []
                return ExecResult(0, stdout=json.dumps({"gate.findings": found}))
            return await super().__call__(cmd, cwd, env, **kw)

    tasks = _tasks(tmp_path / "t.yaml", {"id": "T-1"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, Paid({"T-1": look}), Gate()))
    assert outcome.ok, outcome.error
    (row,) = status_document(runs)["rows"]
    lines = {_text([line]).split("  ")[0].split(" ", 1)[-1]: line for line in row["detail"] if isinstance(line, list)}
    said = {name: re.split(r"\s{2,}", _text([line])) for name, line in lines.items()}
    model = said["impl"][-1]
    assert ":" not in model and model != "script"
    assert said["impl"][-2].startswith("$") and said["review"][-3].startswith("$")
    assert said["review"][-2:] == [model, "pass · clean"]
    assert said["gate"][-2:] == ["script", "1 finding"] and said["gate ↻2"][-2:] == ["script", "clean"]
    assert said["commit"][-1] == "script"
    # what went well without an agent steps back, a red gate does not
    dim = {name for name, line in lines.items() if all(isinstance(p, dict) and p["tone"] == "dim" for p in line)}
    assert {"gate ↻2", "commit"} <= dim and not dim & {"gate", "impl", "review"}
    costs = [float(m) for line in said.values() for m in re.findall(r"^\$(\S+)$", "\n".join(line), re.MULTILINE)]
    assert f"${sum(costs):.2f}" in _text(row["detail"][:1]) and "since" not in _text(row["detail"][:1])
    assert _text(live[0]["detail"][:1]).startswith("since ")


def test_a_failed_step_keeps_its_whole_error_in_the_history_after_the_unit_went_on(tmp_path: Path) -> None:
    data = _serial()
    data["modules"]["gate"] = {"type": "exec", "cmd": "gate {{task.id}}"}
    data["flows"]["unit"] = [{"use": "impl"}, {"use": "gate", "on_fail": {"goto": "impl", "max": 1}}, {"use": "commit"}]
    error = "\n".join(f"line {n} " + "x" * 150 for n in range(30))
    gates = [0]

    class Gate(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            gates[0] += cmd.startswith("gate")
            if cmd.startswith("gate") and gates[0] == 1:
                return ExecResult(1, stderr=error)
            return await super().__call__(cmd, cwd, env, **kw)

    tasks = _tasks(tmp_path / "t.yaml", {"id": "T-1"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), Gate()))
    assert outcome.ok, outcome.error
    lines = _text(status_document(tmp_path / "runs")["rows"][0]["detail"]).splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("✗ gate"))
    kept = [line.strip() for line in lines[at:]]
    assert all(line.strip() in kept for line in error.splitlines())


def test_a_step_far_beyond_its_usual_time_turns_the_row_warn(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    seen: dict[str, Any] = {}

    def look(name: str) -> Callable[[SessionRequest], None]:
        def at(req: SessionRequest) -> None:
            assert req.log_path is not None
            req.log_path.parent.mkdir(parents=True, exist_ok=True)
            req.log_path.write_text("step\n", encoding="utf-8")
            os.utime(req.log_path, (time.time() + 300, time.time() + 300))  # the session wrote just now
            seen[name] = _rows(status_document(runs, now=time.time() + 300))[name]

        return at

    tasks = _tasks(tmp_path / "t.yaml", *({"id": f"T-{n}"} for n in range(1, 5)))
    harness = Looking({f"T-{n}": look(f"T-{n}") for n in range(1, 5)})
    _wave(_engine(WorkflowSpec.model_validate(_serial()), tmp_path, tasks, harness, Execs()))
    assert seen["T-3"]["tone"] == "live"  # two green runs of the step are no measure yet
    assert seen["T-4"]["tone"] == "warn" and seen["T-4"]["status"] == "running"
    assert "usually" in seen["T-4"]["note"] and "usually" in _text(seen["T-4"]["detail"])


def test_a_red_gate_is_no_measure_and_a_step_within_the_green_ones_is_not_slow(tmp_path: Path) -> None:
    """Gates that end at their first line with a finding do not make the next full one look slow."""
    runs = tmp_path / "runs"

    def at(second: int) -> str:
        return f"2026-12-01T10:{second // 60:02}:{second % 60:02}.000000Z"

    def gate(n: int, seconds: int, findings: list[dict[str, str]]) -> None:
        base = {"node_id": "build/gate", "task_id": f"T-{n}"}
        begun = {"flow": "build", "step_id": "gate", "node_type": "exec"}
        events = [
            {"ts": at(0), "event": "run_started", "run_id": f"r{n}", "workflow": "w", "entry": "build"},
            {"ts": at(0), "event": "node_started", **base, **begun},
            {"ts": at(seconds), "event": "node_completed", **base, "outputs": {"gate.findings": findings}},
        ]
        (runs / f"r{n}").mkdir(parents=True)
        text = "".join(json.dumps(e) + "\n" for e in events)
        (runs / f"r{n}" / "events.jsonl").write_text(text, encoding="utf-8")

    for n in range(5):
        gate(n, 1, [{"severity": "high", "body": "busy"}])
    times = _StepTimes(runs)
    assert times.usual("w", "build/gate") is None
    for n, seconds in enumerate((100, 200, 900), 5):
        gate(n, seconds, [])
    usual = _StepTimes(runs).usual("w", "build/gate")
    assert usual == (200, 900)
    reader = StatusReader(runs)
    rec = NodeRecord(node_id="build/gate", flow="build", step_id="gate", node_type="exec", started_at=at(0))
    began = datetime.fromisoformat(at(0)).timestamp()
    state = RunState(workflow="w")
    assert reader._attention(state, rec, None, began + 800) is None  # over twice the median, under the longest
    assert "usually" in (reader._attention(state, rec, None, began + 950) or "")


def test_the_last_activity_is_the_last_line_with_words(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    seen: list[str] = []

    def look(req: SessionRequest) -> None:
        assert req.log_path is not None
        req.log_path.parent.mkdir(parents=True, exist_ok=True)
        req.log_path.write_text('I read the brief.\n{"event": "step_update"}\n', encoding="utf-8")
        (row,) = status_document(runs, decoder_for=lambda _: None)["rows"]
        seen.append(_text(row["detail"]))

    wf = WorkflowSpec.model_validate(_serial())
    _wave(_engine(wf, tmp_path, _tasks(tmp_path / "t.yaml", {"id": "T-1"}), Looking({"T-1": look}), Execs()))
    assert "I read the brief." in seen[0] and "step_update" not in seen[0]


def test_a_silent_session_turns_the_row_warn_and_a_long_command_does_not(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    seen: dict[str, Any] = {}

    def look(req: SessionRequest) -> None:
        assert req.log_path is not None
        req.log_path.parent.mkdir(parents=True, exist_ok=True)
        req.log_path.write_text("step\n", encoding="utf-8")
        seen["early"] = status_document(runs, now=time.time() + 500)["rows"][0]
        seen["late"] = status_document(runs, now=time.time() + 700)["rows"][0]

    class Commit(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("commit"):
                seen["exec"] = status_document(runs, now=time.time() + 700)["rows"][0]
            return await super().__call__(cmd, cwd, env, **kw)

    wf = WorkflowSpec.model_validate(_serial())
    _wave(_engine(wf, tmp_path, _tasks(tmp_path / "t.yaml", {"id": "T-1"}), Looking({"T-1": look}), Commit()))
    assert (seen["early"]["tone"], seen["late"]["tone"], seen["exec"]["tone"]) == ("live", "warn", "live")
    assert "silent" in seen["late"]["note"] and seen["late"]["last_activity"]


def test_a_state_file_and_journal_without_titles_and_folders_still_give_rows(mixed: dict[str, Any]) -> None:
    """A wave an older dopflow runs journals neither the titles nor the lane folders."""
    for path in mixed["runs"].glob("*/events.jsonl"):
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for ev in events:
            ev.pop("titles", None)
            ev.pop("worktree", None)
        path.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")
    rows = _rows(status_document(mixed["runs"]))
    assert rows["T-2"]["title"] == "Lands"  # from its own run
    assert {r["worktree"] for r in rows.values()} == {None}


def test_without_a_run_there_are_no_rows(tmp_path: Path) -> None:
    doc = status_document(tmp_path / "runs")
    assert doc["rows"] == [] and doc["summary"]


# ------------------------------------------------------------------ --watch


class Loop:
    """Runs `watch_status` over `runs`; before each look after the first it applies the next change."""

    def __init__(self, runs: Path, *changes: Callable[[], None]) -> None:
        self.runs = runs
        self.changes: Iterator[Callable[[], None]] = iter(changes)
        self.lines: list[str] = []
        self.counts: list[int] = []
        self.now = time.time()
        self.done = False

    def _sleep(self, seconds: float) -> None:
        assert seconds <= 2
        self.counts.append(len(self.lines))
        self.now += seconds
        if (change := next(self.changes, None)) is None:
            self.done = True
        else:
            change()

    def run(self) -> list[dict[str, Any]]:
        watch_status(
            self.runs, self.lines.append, closed=lambda: self.done, sleep=self._sleep, clock=lambda: self.now
        )
        return [json.loads(line) for line in self.lines]


def test_watch_prints_at_once_and_again_only_when_something_changed(mixed: dict[str, Any]) -> None:
    runs = mixed["runs"]
    state = runs / "scheduler.json"

    def rewrite() -> None:
        data = json.loads(state.read_text(encoding="utf-8"))
        data["updated_at"] = "2026-12-24T23:59:59Z"
        state.write_text(json.dumps(data), encoding="utf-8")

    def nothing() -> None:
        pass

    def error() -> None:
        unit = next(r["run_id"] for r in status_document(runs)["rows"] if r["id"] == "T-2")
        with (runs / unit / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": "2026-12-24T23:59:59Z", "event": "run_closed", "run_id": unit, "reason": "x"}) + "\n")

    loop = Loop(runs, nothing, rewrite, error, nothing)
    docs = loop.run()
    assert loop.counts == [1, 1, 1, 2, 2]
    assert all("\n" not in line for line in loop.lines) and all("rows" in d for d in docs)


def test_watch_goes_on_into_the_next_wave_and_writes_nothing(mixed: dict[str, Any], tmp_path: Path) -> None:
    def files() -> dict[str, int]:
        return {str(p): p.stat().st_mtime_ns for p in mixed["runs"].rglob("*")}

    before: dict[str, int] = {}

    def next_wave() -> None:
        # a wave in another minute sorts after this one, so its folder is renamed forward
        tasks = _tasks(tmp_path / "next.yaml", {"id": "N-1", "title": "Next"})
        _wave(_engine(WorkflowSpec.model_validate(_serial()), tmp_path, tasks, FakeHarness(), Execs()))
        before.update(files())

    docs = Loop(mixed["runs"], next_wave).run()
    assert docs[0]["rows"][0]["id"] == "T-1" and docs[-1]["rows"][0]["id"] == "N-1"
    assert files() == before


# a suite run as a shell's background job inherits an ignored SIGINT, which a terminal's `dop` does not
_DOP = "import signal; signal.signal(signal.SIGINT, signal.default_int_handler); from dopflow.cli import app; app()"


def _watch(runs: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", _DOP, "status", "--json", "--watch", "--runs-dir", str(runs)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


@pytest.mark.parametrize("how", [signal.SIGINT, signal.SIGTERM, None])
def test_watch_ends_without_a_traceback(mixed: dict[str, Any], how: signal.Signals | None) -> None:
    proc = _watch(mixed["runs"])
    assert proc.stdout is not None and proc.stderr is not None
    try:
        assert select.select([proc.stdout], [], [], BOUND_S)[0], "no first document"
        assert json.loads(proc.stdout.readline())["rows"]
        if how is None:
            proc.stdout.close()  # nobody reads any more, and nothing changes that it would have to write
        else:
            proc.send_signal(how)
        proc.wait(BOUND_S)
        assert proc.stderr.read() == b""
    finally:
        proc.kill()
        proc.stderr.close()
        proc.stdout.close()


@pytest.mark.parametrize("flags", [["--watch"], ["--json", "--context", "--watch"]])
def test_watch_goes_with_json_alone(tmp_path: Path, flags: list[str]) -> None:
    res = CliRunner().invoke(app, ["status", *flags, "--runs-dir", str(tmp_path)])
    assert res.exit_code == 2
