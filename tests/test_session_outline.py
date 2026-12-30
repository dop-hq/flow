"""`dop session outline`: every attempt of a run as one JSON document a yard-tui outline window reads."""

import json
import os
import shutil
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from test_session_view import SOLO, UNIT, WAVE, Journal, _event, _run
from typer.testing import CliRunner

from dopflow import journal as journal_module
from dopflow.cli import app
from dopflow.engine.nodes import _exec_log_header
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.ownership import run_lock
from dopflow.protocols import LogStep
from dopflow.run_read import read_run
from dopflow.testing import FakeRunnerAdapter

ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = [ROOT / "examples" / "yard-tui.toml", ROOT / "src" / "dopflow" / "starter" / "yard-tui.toml"]


def _steps(lines: Sequence[str]) -> list[LogStep]:
    return [LogStep.model_validate_json(line) for line in lines]


@pytest.fixture
def harness():
    def register(reader: Any = _steps) -> None:
        register_harness("fake", lambda **_: FakeRunnerAdapter("fake", reader=reader))

    register()
    yield register
    unregister_harness("fake")


def _exec(j: Journal, step: str, *, attempt: int = 1, log: str | None = None, task: str = "T-1") -> None:
    path = j.dir / "logs" / f"{step}-{attempt}.log"
    if log is not None:
        path.write_text(log, encoding="utf-8")
    j.add(
        _event(
            "node_started", node_id=f"build/{step}", task_id=task, flow="build", step_id=step, node_type="exec",
            attempt=attempt, log_path=str(path),
        )
    )


def _end(kind: str, step: str, task: str = "T-1", **fields: Any) -> dict[str, Any]:
    return _event(f"node_{kind}", node_id=f"build/{step}", task_id=task, duration_ms=1000, **fields)


def _log(j: Journal, step: str, *steps: LogStep, attempt: int = 1) -> None:
    with (j.dir / "logs" / f"{step}-{attempt}.jsonl").open("a", encoding="utf-8") as fh:
        fh.writelines(s.model_dump_json() + "\n" for s in steps)


def _outline(runs: Path, run_id: str = UNIT, code: int = 0) -> Any:
    res = CliRunner().invoke(app, ["session", "outline", run_id, "--runs-dir", str(runs)])
    assert res.exit_code == code, res.output
    return json.loads(res.stdout) if code == 0 else res.output


def _entry(section: dict[str, Any], entry: str) -> dict[str, Any]:
    return next(e for e in section["entries"] if e["id"] == entry)


def _text(entry: dict[str, Any]) -> str:
    return "\n".join(ln if isinstance(ln, str) else ln["text"] for ln in entry["lines"])


@pytest.fixture
def unit(tmp_path: Path) -> Journal:
    """implement, a failed gate, a review with a high finding, and a second implement that runs."""
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT, only_task="T-1"))
    j.start("implement", "T-1", "Build it.\nNo findings.")
    _log(j, "implement", LogStep(kind="text", text="Done."), LogStep(kind="tool", title="Bash", text="ls", output="\n".join(f"o{i}" for i in range(40))))
    j.add(_end("completed", "implement"))
    _exec(j, "gate", log="$ make gate\n[stdout] 1 failed\nexit 2\n")
    j.add(_end("failed", "gate", error="[stdout]\n1 failed", cmd="make gate", exit_code=2))
    j.start("review", "T-1", "Review it.")
    finding = {"id": "F1", "file": "a.py", "line": 7, "severity": "high", "body": "off by one\x1b[31m\x07"}
    j.add(_end("completed", "review", outputs={"review.findings": [finding], "review.note": "ok"}))
    j.start("implement", "T-1", "Build it.\nFix F1.", attempt=2)
    _log(j, "implement", LogStep(kind="text", text="Fixing."), attempt=2)
    return j


def test_one_section_per_attempt_with_input_session_and_output(unit: Journal, harness: Any) -> None:
    doc = _outline(unit.dir.parent)
    assert [s["title"] for s in doc["sections"]] == ["implement #1", "gate #1", "review #1", "implement #2"]
    assert len({s["id"] for s in doc["sections"]}) == 4
    for section in doc["sections"]:
        ids = [e["id"] for e in section["entries"]]
        assert {"input", "session", "output"} <= set(ids)
        assert all(e["lines"] for e in section["entries"])
    first, gate = doc["sections"][:2]
    assert "Build it." in _text(_entry(first, "input"))
    session = _text(_entry(first, "session"))
    assert "Done." in session and "Bash" in session and "… 22 lines left out …" in session and "o20" not in session
    assert _text(_entry(gate, "input")) == "make gate"
    assert "[stdout] 1 failed" in _text(_entry(gate, "session"))
    output = _text(_entry(gate, "output"))
    assert "exit 2" in output and "1 failed" in output
    assert _entry(first, "session")["file"].endswith("implement-1.jsonl")


def test_the_second_attempt_starts_with_the_change_of_its_prompt(unit: Journal, harness: Any) -> None:
    section = _outline(unit.dir.parent)["sections"][3]
    assert [e["id"] for e in section["entries"]] == ["input", "prompt", "session", "output"]
    diff, whole = _entry(section, "input"), _entry(section, "prompt")
    assert "-No findings." in _text(diff) and "+Fix F1." in _text(diff) and diff["open"]
    assert "Build it.\nFix F1." == _text(whole) and not whole["open"]


def test_failures_and_high_findings_are_red_and_outside_text_is_data(unit: Journal, harness: Any) -> None:
    doc = _outline(unit.dir.parent)
    red = [(s["title"], e["id"]) for s in doc["sections"] for e in s["entries"] if e.get("red")]
    assert red == [("gate #1", "output"), ("review #1", "output")]
    review = _entry(doc["sections"][2], "output")
    assert "high F1 a.py:7" in _text(review) and "off by one" in _text(review) and "review.note: ok" in _text(review)
    assert review["copy"] == "a.py:7" and review["open"]
    dumped = json.dumps(doc, ensure_ascii=False)
    assert "\\u001b" not in dumped and "\\u0007" not in dumped
    assert doc["note"].endswith("2 red")


def test_a_live_run_opens_what_runs_and_a_further_call_holds_more(unit: Journal, harness: Any) -> None:
    runs = unit.dir.parent
    with run_lock(runs, UNIT):
        doc = _outline(runs)
        assert doc["live"] is True and doc["note"].startswith("running")
        assert [s["open"] for s in doc["sections"]] == [False, False, False, True]
        assert _entry(doc["sections"][3], "session")["open"]
        _log(unit, "implement", LogStep(kind="text", text="Logged since."), attempt=2)
        again = _outline(runs)
        assert "Logged since." in _text(_entry(again["sections"][3], "session"))
        assert [s["id"] for s in again["sections"]] == [s["id"] for s in doc["sections"]]
    ended = _outline(runs)
    assert ended["live"] is False and "interrupted" in ended["sections"][3]["note"]
    assert not any(s["open"] for s in ended["sections"])


def test_a_running_exec_step_names_its_command_from_the_log(tmp_path: Path) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    _exec(j, "gate", log="$ make \\\n  gate\n# ran as: bwrap make\n")
    with run_lock(tmp_path, UNIT):
        section = _outline(tmp_path)["sections"][0]
    assert _text(_entry(section, "input")) == "make \\\n  gate"
    assert "no output yet" in _text(_entry(section, "output"))


def test_what_is_missing_is_named(unit: Journal, harness: Any) -> None:
    (unit.dir / "artifacts" / "prompt-1.md").unlink()
    (unit.dir / "logs" / "gate-1.log").unlink()
    harness(None)
    unit.add(_event("node_started", node_id="build/old", task_id="T-1", flow="build", step_id="old", node_type="agent"))
    doc = _outline(unit.dir.parent)
    implement, gate, _, second, old = doc["sections"]
    assert "not kept" in _text(_entry(implement, "input"))
    assert "no session log" in _text(_entry(gate, "session")) and "gate-1.log" in _text(_entry(gate, "session"))
    assert "no log reader" in _text(_entry(second, "session")) and "Fixing." in _text(_entry(second, "session"))
    assert "#1 is not kept" in _text(_entry(second, "input"))
    assert "no prompt was kept" in _text(_entry(old, "input"))
    assert "no session log" in _text(_entry(old, "session"))


def test_a_log_its_reader_fails_on_is_named(unit: Journal, harness: Any) -> None:
    (unit.dir / "logs" / "implement-1.jsonl").write_text("not json\n", encoding="utf-8")
    assert "cannot be read" in _text(_entry(_outline(unit.dir.parent)["sections"][0], "session"))


def test_a_wave_run_shows_its_own_steps_and_names_its_unit_runs(tmp_path: Path) -> None:
    wave = Journal(tmp_path, WAVE)
    wave.add(_run(WAVE, wave_units=["T-1"]), _event("unit_run_started", node_id="wave/lanes", unit="T-1", run_id=UNIT, lane="l"))
    _exec(wave, "prepare", task=WAVE, log="$ true\nexit 0\n")
    unit = Journal(tmp_path, UNIT)
    unit.add(_run(UNIT, wave_run=WAVE, only_task="T-1"))
    _exec(unit, "gate", log="$ true\n")
    doc = _outline(tmp_path, WAVE)
    assert [s["title"] for s in doc["sections"]] == ["prepare #1", "unit runs"]
    (entry,) = doc["sections"][1]["entries"]
    assert entry["copy"] == f"dop session outline {UNIT}" and UNIT in entry["title"]


def test_an_unknown_run_and_an_unreadable_journal_exit_with_a_message(tmp_path: Path) -> None:
    assert "no run" in _outline(tmp_path, SOLO, code=1)
    assert "no run" in _outline(tmp_path, "..", code=1)
    j = Journal(tmp_path, SOLO)
    (j.dir / "events.jsonl").write_text('{"event": "run_started"}\n', encoding="utf-8")
    assert "cannot be read" in _outline(tmp_path, SOLO, code=1)


@pytest.mark.parametrize("manifest", MANIFESTS, ids=["example", "starter"])
def test_manifest_opens_the_outline_on_capital_l_of_the_unit_and_run_views(manifest: Path, tmp_path: Path) -> None:
    views = tomllib.loads(manifest.read_text(encoding="utf-8"))["views"]
    for view in (v for v in views if v["title"] in ("Scheduler", "Runs")):
        action = next(a for a in view["actions"] if a["key"] == "L")
        assert action["run"] == ["dop", "session", "outline", "{run_id}"]
        assert action["show"] == "outline" and action["follow"] == 2
    if yard_tui := shutil.which("yard-tui"):
        written = tmp_path / ".dopflow" / "yard-tui.toml"
        written.parent.mkdir()
        written.write_text(manifest.read_text(encoding="utf-8").replace("@CWD@", ".."), encoding="utf-8")
        check = subprocess.run([yard_tui, "--manifest", str(written), "--check"], check=False, capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr


def test_a_wave_notes_a_unit_run_a_process_owns_as_running(tmp_path: Path) -> None:
    wave = Journal(tmp_path, WAVE)
    started = [
        _event("unit_run_started", node_id="wave/lanes", unit=unit_id, run_id=run_id, lane="l")
        for unit_id, run_id in (("T-1", UNIT), ("T-2", SOLO))
    ]
    wave.add(_run(WAVE, wave_units=["T-1", "T-2"]), *started)
    Journal(tmp_path, UNIT).add(_run(UNIT, wave_run=WAVE, only_task="T-1"))
    with run_lock(tmp_path, WAVE), run_lock(tmp_path, UNIT):
        notes = [e["note"] for e in _outline(tmp_path, WAVE)["sections"][-1]["entries"]]
    assert notes == ["running", "no journal"]
    assert _outline(tmp_path, WAVE)["sections"][-1]["entries"][0]["note"] == "interrupted"


def test_a_multi_line_error_and_waiting_reason_keep_their_lines(tmp_path: Path) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    error = "[stderr]\nwarn: x\n[stdout]\n1 failed"
    _exec(j, "gate", log="$ make\nexit 2\n")
    j.add(_end("failed", "gate", error=error, cmd="make", exit_code=2))
    _exec(j, "land", log="$ land\nexit 75\n")
    j.add(_end("waiting", "land", reason="lock held\ntry later", cmd="land", exit_code=75))
    gate, land = _outline(tmp_path)["sections"]
    assert _entry(gate, "output")["copy"] == error
    assert "lock held\ntry later" in _text(_entry(land, "output"))


@pytest.mark.parametrize(
    "command",
    ["set -e\n# build first\nmake build\nmake test", "make\nexit 0\nmake more", "# exit codes matter\nmake"],
)
def test_the_command_of_a_running_exec_step_is_whole(tmp_path: Path, command: str) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    _exec(j, "gate")
    path = j.dir / "logs" / "gate-1.log"
    _exec_log_header(path, command, "bwrap x")
    with path.open("a", encoding="utf-8") as fh:
        fh.write("# exit 75: retry 1/2 in 5s\n")
    with run_lock(tmp_path, UNIT):
        section = _outline(tmp_path)["sections"][0]
    assert _text(_entry(section, "input")) == command


def test_a_failed_attempt_and_an_exit_code_are_each_red_by_themselves(tmp_path: Path, harness: Any) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    j.start("implement", "T-1", "Build it.")
    j.add(_end("failed", "implement", error="boom"))
    _exec(j, "gate", log="$ make\nexit 1\n")
    j.add(_end("completed", "gate", cmd="make", exit_code=1))
    _exec(j, "land", log="$ land\nexit 75\n")
    j.add(_end("waiting", "land", reason="busy", cmd="land", exit_code=75))
    sections = _outline(tmp_path)["sections"]
    assert [_entry(s, "output").get("red") for s in sections] == [True, True, True]
    assert "exit 75" in _text(_entry(sections[2], "output"))


def test_single_line_fields_carry_no_control_characters(unit: Journal, harness: Any) -> None:
    finding = {"id": "F9", "file": "b\x1b[31m\x07.py", "severity": "high", "body": "x"}
    j = unit
    j.start("review", "T-1", "Again.", attempt=2)
    j.add(_end("completed", "review", outputs={"review.findings": [finding], "review.note": "o\x1b[0mk\x07\u202e"}))
    output = _entry(_outline(j.dir.parent)["sections"][-1], "output")
    assert output["copy"] == "b.py"
    assert "review.note: ok" in _text(output).split("\n")


def test_a_step_that_runs_no_command_says_so(tmp_path: Path) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(
        _run(UNIT),
        _event("node_started", node_id="build/file", task_id="T-1", flow="build", step_id="file", node_type="file-tasks"),
        _end("completed", "file"),
    )
    section = _outline(tmp_path)["sections"][0]
    assert _text(_entry(section, "input")) == "a file-tasks step runs no command"
    assert _text(_entry(section, "session")) == "a file-tasks step writes no log"


@pytest.mark.parametrize("node_type", ["exec", "agent"])
def test_a_failed_attempt_the_run_parks_on_stays_red(tmp_path: Path, harness: Any, node_type: str) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    if node_type == "exec":
        _exec(j, "gate", log="$ make\n[stdout] 1 failed\nexit 2\n")
        j.add(_end("failed", "gate", error="1 failed", cmd="make", exit_code=2))
    else:
        j.start("gate", "T-1", "Build it.")
        j.add(_end("failed", "gate", error="1 failed"))
    j.add(_end("waiting", "gate", reason="parked", parks_step=True))
    (attempt,) = read_run(tmp_path, UNIT).attempts
    expected = ("make", 2) if node_type == "exec" else (None, None)
    assert (attempt.status, attempt.cmd, attempt.exit_code) == ("waiting", *expected)
    output = _entry(_outline(tmp_path)["sections"][0], "output")
    assert output["red"] and output["open"]
    assert "waiting: parked" in _text(output)
    assert ("exit 2" in _text(output)) == (node_type == "exec")


def test_a_running_command_that_ends_like_a_result_line_is_whole(tmp_path: Path) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    _exec(j, "gate")
    cmd = "make\nexit 0"
    _exec_log_header(j.dir / "logs" / "gate-1.log", cmd, cmd)
    with run_lock(tmp_path, UNIT):
        assert _text(_entry(_outline(tmp_path)["sections"][0], "input")) == cmd
    # no process runs it: the last line is the result a crash left without its journaled end
    assert _text(_entry(_outline(tmp_path)["sections"][0], "input")) == "make"


def test_a_long_waiting_reason_is_shortened(tmp_path: Path) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    _exec(j, "land", log="$ land\nexit 75\n")
    reason = "\n".join(f"l{i}" for i in range(3000))
    j.add(_end("waiting", "land", reason=reason, cmd="land", exit_code=75))
    output = _entry(_outline(tmp_path)["sections"][0], "output")
    assert "lines left out" in _text(output) and len(output["lines"]) < 40
    assert "waiting: l0" in _text(output)


@pytest.mark.parametrize("attempts", [2, 8])
def test_the_journal_of_the_run_is_read_as_often_whatever_the_attempts(
    tmp_path: Path, harness: Any, monkeypatch: pytest.MonkeyPatch, attempts: int
) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    for n in range(1, attempts + 1):
        j.start("implement", "T-1", "Build it.", attempt=n)
        _log(j, "implement", LogStep(kind="text", text=f"Round {n}."), attempt=n)
        j.add(_end("completed", "implement"))
    reads: list[Path] = []
    real = journal_module.read_records

    def counted(path: Path) -> Any:
        reads.append(path)
        return real(path)

    monkeypatch.setattr(journal_module, "read_records", counted)
    doc = _outline(tmp_path)
    assert [f"Round {n}." in _text(_entry(s, "session")) for n, s in enumerate(doc["sections"], 1)] == [True] * attempts
    assert reads.count(j.dir / "events.jsonl") == 3


def test_a_parked_step_that_ran_again_reads_as_failed_and_parked(tmp_path: Path) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    _exec(j, "gate", log="$ make\nexit 1\n")
    j.add(_end("failed", "gate", error="boom", cmd="make", exit_code=1))
    j.add(_end("waiting", "gate", reason="exit 1", parks_step=True))
    parked = _outline(tmp_path)["sections"][0]
    assert parked["note"].startswith("waiting") and "waiting: exit 1" in _text(_entry(parked, "output"))
    j.add(_run(UNIT, resumed=True))
    _exec(j, "gate", attempt=2, log="$ make\nexit 0\n")
    j.add(_end("completed", "gate", cmd="make", exit_code=0))
    j.add(_event("run_completed", run_id=UNIT, ok=True))
    first, second = _outline(tmp_path)["sections"]
    assert first["note"].startswith("failed") and first["tone"] == "bad"
    output = _text(_entry(first, "output"))
    assert "parked: exit 1" in output and "waiting:" not in output and "boom" in output
    assert second["note"].startswith("completed") and "parked" not in _text(_entry(second, "output"))


def test_a_parked_command_a_resume_runs_again_is_not_red(tmp_path: Path) -> None:
    j = Journal(tmp_path, UNIT)
    j.add(_run(UNIT))
    _exec(j, "land", log="$ land\nexit 75\n")
    j.add(_end("waiting", "land", reason="busy", cmd="land", exit_code=75))
    j.add(_run(UNIT, resumed=True))
    _exec(j, "land", log="$ land\n")
    with run_lock(tmp_path, UNIT):
        (attempt,) = read_run(tmp_path, UNIT).attempts
        assert (attempt.status, attempt.cmd, attempt.exit_code) == ("running", None, None)
        output = _entry(_outline(tmp_path)["sections"][0], "output")
    assert not output.get("red") and "exit 75" not in _text(output)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
@pytest.mark.parametrize("unreadable", ["exec log", "running exec log", "prompt", "earlier prompt"])
def test_a_file_that_cannot_be_read_is_named_in_its_entry_and_the_rest_shows(
    unit: Journal, harness: Any, unreadable: str
) -> None:
    if unreadable == "running exec log":  # no journaled command: the log alone names it
        _exec(unit, "lint", log="$ make lint\n")
    prompts = [unit.dir / "artifacts" / f"prompt-{n}.md" for n in (1, 3)]  # implement #1 and #2
    path = {
        "exec log": unit.dir / "logs" / "gate-1.log",
        "running exec log": unit.dir / "logs" / "lint-1.log",
        "prompt": prompts[-1],
        "earlier prompt": prompts[0],
    }[unreadable]
    path.chmod(0)
    try:
        sections = {s["title"]: s for s in _outline(unit.dir.parent)["sections"]}
    finally:
        path.chmod(0o644)

    assert len(sections) == (5 if unreadable == "running exec log" else 4)
    gate, second = sections["gate #1"], sections["implement #2"]
    if unreadable == "exec log":
        assert _text(_entry(gate, "input")) == "make gate"
        named = _entry(gate, "session")
    elif unreadable == "running exec log":
        lint = sections["lint #1"]
        assert "cannot be read" in _text(_entry(lint, "input"))
        named = _entry(lint, "session")
    elif unreadable == "prompt":
        assert "cannot be read" in _text(_entry(second, "input"))
        named = _entry(second, "prompt")
        assert "file" not in named
    else:
        assert "the prompt of #1 cannot be read" in _text(_entry(second, "input"))
        named = _entry(sections["implement #1"], "input")
    assert "cannot be read" in _text(named) and str(path) in _text(named)


@pytest.mark.skipif(os.geteuid() == 0, reason="root enters every folder")
@pytest.mark.parametrize("folder", ["logs", "artifacts"])
def test_a_folder_that_cannot_be_entered_is_named_in_its_entries_and_the_rest_shows(
    unit: Journal, harness: Any, folder: str
) -> None:
    _exec(unit, "lint", log="$ make lint\n")  # running: no journaled command, the log alone names it
    (unit.dir / "artifacts" / "policy.yaml").write_text("{}", encoding="utf-8")
    unit.add(_run(UNIT, resumed=True, policy_file={"path": "p", "sha256": "0", "copy_path": "artifacts/policy.yaml"}))
    unit.start("triage", "T-1", "Sort it.")  # a running agent, whose live usage its log holds
    path = unit.dir / folder
    path.chmod(0)
    try:
        sections = {s["title"]: s for s in _outline(unit.dir.parent)["sections"]}
    finally:
        path.chmod(0o755)

    assert len(sections) == 6
    gate, second = sections["gate #1"], sections["implement #2"]
    if folder == "logs":
        assert _text(_entry(gate, "input")) == "make gate"
        assert "cannot be read" in _text(_entry(sections["lint #1"], "input"))
        for named in (_entry(gate, "session"), _entry(second, "session"), _entry(sections["lint #1"], "session")):
            assert "cannot be read" in _text(named) and str(path) in _text(named)
    else:
        assert "cannot be read" in _text(_entry(second, "input"))
        assert "the prompt of #1 cannot be read" in _text(_entry(second, "input"))
        named = _entry(second, "prompt")
        assert "cannot be read" in _text(named) and str(path) in _text(named)
        assert "file" not in named


def test_a_logs_link_that_loops_is_named_as_one_that_cannot_be_read(unit: Journal, harness: Any) -> None:
    logs = unit.dir / "logs"
    shutil.rmtree(logs)
    logs.symlink_to("logs")

    sections = {s["title"]: s for s in _outline(unit.dir.parent)["sections"]}

    session = _text(_entry(sections["gate #1"], "session"))
    assert "cannot be read" in session and "does not exist" not in session and str(logs) in session
