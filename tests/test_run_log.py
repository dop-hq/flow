"""`dop run --log`: journal events printed live, one line each."""

import json
import re
from pathlib import Path

from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.journal import (
    EdgeTakenEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    ToolDeniedEvent,
    format_event,
)
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult


class _Harness:
    supports_subagents = False

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        return SessionResult(ok=True, session_id="s-1", text="done", tokens=120, cost_usd=0.01)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _write_inputs(tmp_path: Path) -> tuple[Path, Path]:
    wf_file = tmp_path / "workflow.yaml"
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n  - id: TASK-1\n    title: Log me\n    status: ready\n    tier: standard\n",
        encoding="utf-8",
    )
    wf = {
        "version": 1,
        "name": "log-demo",
        "entry": "build",
        "tasks": {"provider": "yaml"},
        "modules": {
            "impl": {
                "type": "agent",
                "requires": "llm(task:{{task.tier}})",
                "access": "worktree-write",
                "prompt": "Implement {{task.id}}",
            },
            "gate": {"type": "exec", "cmd": "echo gate"},
        },
        "flows": {"build": [{"use": "impl"}, {"use": "gate"}]},
    }
    wf_file.write_text(json.dumps(wf), encoding="utf-8")
    return wf_file, tasks_file


def _run(tmp_path: Path, *extra: str):
    wf_file, tasks_file = _write_inputs(tmp_path)
    register_harness("fake", lambda: _Harness())
    try:
        return CliRunner().invoke(
            app,
            [
                "run", str(wf_file), "--only", "TASK-1", "--harness", "fake",
                "--policy", str(tmp_path / "no-policy.yaml"),
                "--tasks", str(tasks_file), "--repo", str(tmp_path),
                "--runs-dir", str(tmp_path / "runs"), *extra,
            ],
        )
    finally:
        unregister_harness("fake")


def test_run_log_prints_one_line_per_journal_event(tmp_path: Path) -> None:
    (tmp_path / "no-policy.yaml").write_text(
        "version: 1\naccounts:\n  p:\n    harness: claude\n", encoding="utf-8"
    )
    res = _run(tmp_path, "--log")
    assert res.exit_code == 0, res.output
    lines = res.output.splitlines()
    assert any("run_started" in ln and "TASK-1" in ln for ln in lines)
    started = [ln for ln in lines if "node_started" in ln and "build/impl" in ln]
    assert len(started) == 1 and "fake" in started[0]
    assert any("node_completed" in ln and "build/gate" in ln for ln in lines)
    assert any("run_completed" in ln for ln in lines)


def test_run_without_log_prints_only_the_summary(tmp_path: Path) -> None:
    (tmp_path / "no-policy.yaml").write_text(
        "version: 1\naccounts:\n  p:\n    harness: claude\n", encoding="utf-8"
    )
    res = _run(tmp_path)
    assert res.exit_code == 0, res.output
    assert "node_started" not in res.output


def test_run_help_documents_log() -> None:
    res = CliRunner().invoke(app, ["run", "--help"])
    assert res.exit_code == 0
    assert "--log" in re.sub(r"\x1b\[[0-9;]*m", "", res.output)


def test_format_event_names_the_facts_of_each_event() -> None:
    started = format_event(
        NodeStartedEvent(
            node_id="build/implement", flow="build", step_id="implement", node_type="agent", task_id="T-1",
            attempt=2, harness="claude", model="sonnet", log_path="/r/logs/build_implement-2.jsonl",
        ),
        run_id="20261209-1429-9fda",
    )
    assert "build/implement" in started and "20261209-1429-9fda/T-1/implement#2 · claude:sonnet" in started
    assert "/r/logs/build_implement-2.jsonl" in started

    done = format_event(
        NodeCompletedEvent(node_id="build/review", tokens=1200, cost_usd=0.1234, duration_ms=20500,
                           outputs={"review.findings": []})
    )
    assert "build/review" in done and "tokens=1200" in done and "$0.1234" in done and "20.5s" in done
    assert "review.findings" in done

    failed = format_event(NodeFailedEvent(node_id="build/gate", end_kind="error", error="exit 1\nmore"))
    assert "build/gate" in failed and "exit 1" in failed and "\n" not in failed

    denied = format_event(ToolDeniedEvent(node_id="build/implement", tool="Bash", reason="no"))
    assert "Bash" in denied and "no" in denied

    edge = format_event(
        EdgeTakenEvent(node_id="build/gate", flow="build", step_id="gate", edge="on_fail",
                             target="implement", count=1)
    )
    assert "on_fail" in edge and "implement" in edge and "1" in edge


_FINDINGS = [
    {"severity": "high", "title": "a", "detail": "x\ny"},
    {"severity": "low", "title": "b", "detail": "z"},
]
_CRITERIA = [{"id": 1, "met": True}, {"id": 2, "met": False}, {"id": 3, "met": True}]
_MESSAGE = "Summarize outputs on the --log line\n\nThe body explains why.\nAnd more."


def _completed(**outputs: object) -> NodeCompletedEvent:
    return NodeCompletedEvent(node_id="build/review", tokens=1, duration_ms=1000, outputs=outputs)


def test_completed_line_summarizes_outputs_by_json_shape() -> None:
    line = format_event(
        _completed(**{"review.findings": _FINDINGS, "review.criteria": _CRITERIA, "commit.message": _MESSAGE,
                      "x.files": ["a", "b", "c"], "x.count": 7, "x.empty": []})
    )
    assert "review.findings: 2 (high 1, low 1)" in line
    assert "review.criteria: 2/3 met" in line
    assert "commit.message: Summarize outputs on the --log line…" in line
    assert "The body" not in line and "\\n" not in line and "\n" not in line
    assert "x.files: 3" in line and "x.count: 7" in line and "x.empty: 0" in line


def test_long_strings_and_values_are_cut_with_ellipsis() -> None:
    line = format_event(_completed(**{"a.text": "w" * 500, "a.obj": {"k": "v" * 500}}))
    assert "w" * 500 not in line and "w…" in line
    assert "v" * 500 not in line and '{"k": "vvv' in line
    assert len(line) < 300


def test_summary_does_not_depend_on_the_output_name() -> None:
    a = format_event(_completed(**{"review.findings": _FINDINGS}))
    b = format_event(_completed(**{"scan.issues": _FINDINGS}))
    assert a.split("review.findings: ")[1] == b.split("scan.issues: ")[1]


def test_full_prints_outputs_whole() -> None:
    outputs = {"review.findings": _FINDINGS, "commit.message": _MESSAGE}
    line = format_event(_completed(**outputs), full=True)
    assert json.dumps(_FINDINGS, ensure_ascii=False) in line
    assert "The body explains why." in line and "\n" not in line


def test_paths_inside_the_run_directory_print_relative(tmp_path: Path) -> None:
    from dopflow.journal import RunStartedEvent

    runs = tmp_path / "runs"
    run_dir = runs / "R1"
    started = format_event(RunStartedEvent(run_id="R1", workflow="wf", entry="build"), runs_dir=runs)
    assert f"dir {run_dir}" in started
    node = format_event(
        NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", node_type="agent",
                         attempt=1, harness="claude", log_path=str(run_dir / "logs" / "build_implement-1.jsonl")),
        runs_dir=runs,
    )
    assert "log logs/build_implement-1.jsonl" in node and str(tmp_path) not in node
    outside = format_event(
        NodeStartedEvent(node_id="n", flow="f", step_id="s", node_type="agent", attempt=1,
                         log_path="/elsewhere/x.jsonl"),
        runs_dir=runs,
    )
    assert "log /elsewhere/x.jsonl" in outside


def test_run_log_cuts_lines_to_the_terminal_width_only_on_a_terminal(monkeypatch) -> None:
    import io

    from rich.console import Console

    from dopflow import cli

    ev = _completed(**{"a.text": "w" * 59, "b.text": "q" * 59, "c.text": "r" * 59})
    tty = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=tty, force_terminal=True, width=70))
    cli._print_log(cli._format_log_line(ev, runs_dir=Path("runs"), full=False))
    out = tty.getvalue().splitlines()
    assert len(out) == 1 and len(out[0]) <= 70 and out[0].endswith("…")

    pipe = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=pipe, force_terminal=False, width=70))
    cli._print_log(cli._format_log_line(ev, runs_dir=Path("runs"), full=False))
    out = pipe.getvalue().splitlines()
    assert len(out) == 1 and "r" * 59 in out[0]


def test_run_log_full_prints_outputs_whole(tmp_path: Path) -> None:
    (tmp_path / "no-policy.yaml").write_text(
        "version: 1\naccounts:\n  p:\n    harness: claude\n", encoding="utf-8"
    )
    res = _run(tmp_path, "--log-full")
    assert res.exit_code == 0, res.output
    assert any("node_completed" in ln and "build/gate" in ln for ln in res.output.splitlines())
    started = next(ln for ln in res.output.splitlines() if "run_started" in ln)
    assert "dir " in started
    impl = next(ln for ln in res.output.splitlines() if "node_started" in ln and "build/impl" in ln)
    assert "log logs/" in impl
