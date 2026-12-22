"""`dop session`: the agent sessions of waves and runs, their prompts, what changed and their logs."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.protocols import LogStep
from dopflow.session_view import clean, fenced, list_sessions, readable
from dopflow.testing import FakeRunnerAdapter

WAVE, UNIT, SOLO = "20261201-1000-aaaa", "20261201-1001-bbbb", "20261130-0900-cccc"


def _event(event: str, **fields: Any) -> dict[str, Any]:
    return {"ts": "2026-12-01T10:00:00.000000Z", "event": event, **fields}


def _run(run_id: str, **fields: Any) -> dict[str, Any]:
    return _event("run_started", run_id=run_id, workflow="w", entry="build", **fields)


def _end(step: str, task: str, flow: str = "build", **fields: Any) -> dict[str, Any]:
    return _event("node_completed", node_id=f"{flow}/{step}", task_id=task, duration_ms=61_000, **fields)


class Journal:
    """Writes a run directory event by event; `start` also writes the prompt file it names."""

    def __init__(self, runs_dir: Path, run_id: str) -> None:
        self.dir = runs_dir / run_id
        (self.dir / "artifacts").mkdir(parents=True)
        (self.dir / "logs").mkdir()
        self.count = 0

    def add(self, *events: dict[str, Any]) -> None:
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(e) + "\n" for e in events)

    def start(
        self, step: str, task: str, prompt: str, *, attempt: int = 1, flow: str = "build", session: str = "", **fields: Any
    ) -> None:
        self.count += 1
        rel = f"artifacts/prompt-{self.count}.md"
        (self.dir / rel).write_text(prompt, encoding="utf-8")
        base = {"node_id": f"{flow}/{step}", "task_id": task}
        self.add(
            _event(
                "node_started", **base, flow=flow, step_id=step, node_type="agent", attempt=attempt, harness="fake",
                model="m", prompt_path=rel, log_path=f"runs/{self.dir.name}/logs/{step}-{attempt}.jsonl", **fields,
            ),
            *([_event("session_bound", **base, session_id=session)] if session else []),
        )


@pytest.fixture
def runs(tmp_path: Path) -> Path:
    """A run of its own, then a wave whose one unit run was resumed and went through a review loop."""
    solo = Journal(tmp_path, SOLO)
    solo.add(_run(SOLO, only_task="T-0"))
    solo.start("implement", "T-0", "solo prompt", session="s0")
    solo.add(_event("node_failed", node_id="build/implement", task_id="T-0", error="boom", duration_ms=5))

    wave = Journal(tmp_path, WAVE)
    started = _event("unit_run_started", node_id="wave/lanes", unit="T-1", run_id=UNIT, lane="lane-T-1")
    wave.add(_run(WAVE, wave_units=["T-1"]), started, started)
    wave.start("wave-review", WAVE, "review the wave", flow="wave", session="w1")
    wave.add(_end("wave-review", WAVE, "wave", outputs={"review.findings": []}))

    unit = Journal(tmp_path, UNIT)
    # a unit run's journal opens with its board transition, before its run_started
    unit.add(_event("board_transition", task_id="T-1", task_event="start", status="in_progress", ok=True))
    unit.add(_run(UNIT, wave_run=WAVE, only_task="T-1"))
    unit.start("implement", "T-1", "Build it.\n\nFindings:\n\n\nEnd.", session="s1")
    unit.add(_run(UNIT, wave_run=WAVE, only_task="T-1", resumed=True))
    unit.start("implement", "T-1", "Build it.\n\nFindings:\n\n\nEnd.", session="s1", switch_mode="continue")
    unit.add(_end("implement", "T-1"))
    unit.add(_event("node_started", node_id="build/gate", flow="build", step_id="gate", node_type="exec", task_id="T-1"))
    unit.start("review", "T-1", "Review it.", session="s2")
    unit.add(_end("review", "T-1", outputs={"review.findings": [{"body": "x"}]}))
    findings = json.dumps([{"file": "a.py", "body": "off by one"}])
    unit.start("implement", "T-1", f"Build it.\n\nFindings:\n\n{findings}\nEnd.", attempt=2, session="s1", switch_mode="continue")
    return tmp_path


def _dop(runs: Path, *args: str, code: int = 0) -> str:
    res = CliRunner().invoke(app, ["session", *args, "--runs-dir", str(runs)])
    assert res.exit_code == code, res.output
    return res.output


def test_list_prints_one_row_per_session_start_the_newest_wave_first(runs: Path) -> None:
    rows = json.loads(_dop(runs, "list", "--json"))["sessions"]
    assert [(r["ref"], r["wave"], r["task"], r["context"], r["result"]) for r in rows] == [
        (f"{WAVE}/wave-review#1", WAVE, None, "fresh", "clean"),
        (f"{UNIT}/T-1/implement#1", WAVE, "T-1", "fresh", "interrupted"),
        (f"{UNIT}/T-1/implement#1.2", WAVE, "T-1", "resumed", "ok"),
        (f"{UNIT}/T-1/review#1", WAVE, "T-1", "fresh", "1 finding"),
        (f"{UNIT}/T-1/implement#2", WAVE, "T-1", "resumed", "open"),
        (f"{SOLO}/T-0/implement#1", None, "T-0", "fresh", "failed"),
    ]
    assert rows[2]["duration"] == "1m 1s" and rows[2]["runner"] == "fake:m" and rows[2]["node"] == "build/implement"
    assert rows[-1]["error"] == "boom"
    assert "run_dir" not in rows[0]


def test_list_takes_a_wave_a_unit_run_or_the_last_ones(runs: Path) -> None:
    assert {s.run_id for s in list_sessions(runs, last=1)} == {WAVE, UNIT}
    assert {s.run_id for s in list_sessions(runs, WAVE)} == {WAVE, UNIT}
    assert {s.run_id for s in list_sessions(runs, UNIT)} == {UNIT}
    text = _dop(runs, "list", UNIT)
    assert f"{UNIT}/T-1/implement#1.2" in text and "1 finding" in text
    assert "no run nope" in _dop(runs, "list", "nope", code=1)
    assert json.loads(_dop(runs / "empty", "list", "--json")) == {"sessions": []}


def test_an_open_session_runs_only_while_the_live_scheduler_names_its_run(runs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (runs / "scheduler.json").write_text(json.dumps({"units": {"T-1": {"run_id": UNIT}}}), encoding="utf-8")
    monkeypatch.setattr("dopflow.session_view.scheduler_alive", lambda _: True)
    assert list_sessions(runs, UNIT)[-1].result == "running"
    (runs / "scheduler.json").write_text(json.dumps({"units": {}}), encoding="utf-8")
    assert list_sessions(runs, UNIT)[-1].result == "interrupted"


def test_a_step_name_two_flows_share_is_referenced_with_its_flow(tmp_path: Path) -> None:
    j = Journal(tmp_path, SOLO)
    j.add(_run(SOLO))
    j.start("review", "T-1", "one")
    j.start("review", "T-1", "two", flow="land")
    assert [s.ref for s in list_sessions(tmp_path)] == [f"{SOLO}/T-1/build/review#1", f"{SOLO}/T-1/land/review#1"]
    assert _dop(tmp_path, "prompt", f"{SOLO}/T-1/land/review#1", "--raw") == "two"


def test_prompt_prints_readably_or_as_it_was_sent(runs: Path) -> None:
    ref = f"{UNIT}/T-1/implement#2"
    text = _dop(runs, "prompt", ref)
    assert "**Runner** fake:m" in text
    assert "**Context** resumed: the session goes on from its earlier turns" in text
    assert '```json\n[\n  {\n    "file": "a.py",\n    "body": "off by one"\n  }\n]\n```' in text
    raw = _dop(runs, "prompt", ref, "--raw")
    assert raw == 'Build it.\n\nFindings:\n\n[{"file": "a.py", "body": "off by one"}]\nEnd.'


def test_a_prompt_no_longer_on_disk_is_named_as_gone(runs: Path) -> None:
    (runs / UNIT / "artifacts" / "prompt-1.md").unlink()
    assert json.loads(_dop(runs, "list", UNIT, "--json"))["sessions"][0]["prompt"] == "gone"
    assert "is gone" in _dop(runs, "prompt", f"{UNIT}/T-1/implement#1", code=1)
    assert "is gone" in _dop(runs, "diff", f"{UNIT}/T-1/implement#1.2", code=1)
    assert "no session" in _dop(runs, "prompt", f"{UNIT}/T-1/implement#9", code=1)
    assert "no run" in _dop(runs, "prompt", "../x#1", code=1)


def test_diff_compares_with_the_nodes_previous_session_in_the_run(runs: Path) -> None:
    text = _dop(runs, "diff", f"{UNIT}/T-1/implement#2")
    assert f"Changes since `{UNIT}/T-1/implement#1.2`" in text
    assert '+    "body": "off by one"' in text and "Build it." not in text
    assert "is the same as" in _dop(runs, "diff", f"{UNIT}/T-1/implement#1.2")
    assert "first session in the run" in _dop(runs, "diff", f"{UNIT}/T-1/review#1")


def _steps(lines: Sequence[str]) -> list[LogStep]:
    return [LogStep.model_validate_json(line) for line in lines]


@pytest.fixture
def fake_harness():
    def register(reader: Any) -> None:
        register_harness("fake", lambda **_: FakeRunnerAdapter("fake", reader=reader))

    yield register
    unregister_harness("fake")


def test_log_prints_each_step_as_its_own_block(runs: Path, fake_harness: Any) -> None:
    fake_harness(_steps)
    output = "\n".join(f"line {i}" for i in range(40))
    steps = [
        LogStep(kind="session", title="m-1"),
        LogStep(kind="text", text="First.\nSecond <b>."),
        LogStep(kind="tool", title="Bash", text="ls", output=output),
        LogStep(kind="tool", title="Bash", text="a\nb", output="```\nboom\x1b[31m", failed=True),
        LogStep(kind="result", title="success · 3 turns"),
    ]
    log = runs / UNIT / "logs" / "review-1.jsonl"
    log.write_text("".join(s.model_dump_json() + "\n" for s in steps), encoding="utf-8")
    text = _dop(runs, "log", f"{UNIT}/T-1/review#1")
    assert "**Session started** · m-1\n\nFirst.  \nSecond \\<b>.  \n\n**▸ Bash** `ls`\n\n```\nline 0\n" in text
    assert "line 5\n\n… 22 lines left out …\n\nline 28\n" in text and "line 39\n```" in text
    assert "**▸ Bash**\n\n```\na\nb\n```\n\n*failed:*\n\n````\n```\nboom\n````" in text
    assert text.endswith("**Session ended** · success · 3 turns\n")
    assert "line 20\n" in _dop(runs, "log", f"{UNIT}/T-1/review#1", "--full")


def test_log_without_a_reader_prints_the_raw_lines(runs: Path, fake_harness: Any) -> None:
    fake_harness(None)
    ref = f"{UNIT}/T-1/review#1"
    assert "no session log" in _dop(runs, "log", ref, code=1)
    (runs / UNIT / "logs" / "review-1.jsonl").write_text('{"x": 1}\n', encoding="utf-8")
    text = _dop(runs, "log", ref)
    assert "has no log reader" in text and '```\n{"x": 1}\n```' in text


def test_readable_keeps_what_a_markdown_viewer_would_lose() -> None:
    assert readable("#1 a\n#2 b") == "#1 a  \n#2 b  "
    assert readable("<run-id> of __init__.py, not `<x>` or snake_case") == (
        "\\<run-id> of \\_\\_init\\_\\_.py, not `<x>` or snake_case  "
    )
    assert readable("```\n<a>\n[1]") == "```\n<a>\n[1]\n```"
    assert readable("[]\n[link]") == "[]  \n[link]  "


def test_clean_and_fenced() -> None:
    assert clean("10%\r50%\r100%\r\nok\x1b[0m\tx") == "100%\nok\tx"
    assert fenced("a ```` b") == "`````\na ```` b\n`````"
