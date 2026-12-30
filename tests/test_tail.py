"""`dop tail`: a run's journal and its agent sessions' logs, one readable line each."""

import errno
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

import dopflow.tail
from dopflow import cli
from dopflow.cli import app
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    format_event,
)
from dopflow.tail import Quiet, SessionLine, follow_run, may_be_file, session_log_path
from dopflow.testing import FakeRunnerAdapter

RUN_ID = "20261209-1000-0001"


def _build_synthetic_run(runs_root: Path) -> Path:
    run_dir = runs_root / RUN_ID
    (run_dir / "logs").mkdir(parents=True, exist_ok=True)
    log_rel = f".dopflow/runs/{RUN_ID}/logs"
    events = [
        {"ts": "2026-12-09T10:00:00Z", "event": "run_started", "run_id": RUN_ID,
         "workflow": "demo", "entry": "build", "only_task": "TASK-1", "resumed": False},
        {"ts": "2026-12-09T10:00:01Z", "event": "node_started", "node_id": "build/implement",
         "flow": "build", "step_id": "implement", "module": "implement", "node_type": "agent",
         "task_id": "TASK-1", "attempt": 1, "pool": "p1", "harness": "claude", "model": "sonnet",
         "log_path": f"{log_rel}/build_implement-1.jsonl"},
        {"ts": "2026-12-09T10:00:02Z", "event": "node_completed", "node_id": "build/implement",
         "task_id": "TASK-1", "tokens": 100, "cost_usd": 0.01, "duration_ms": 1000},
        {"ts": "2026-12-09T10:00:03Z", "event": "node_started", "node_id": "build/review",
         "flow": "build", "step_id": "review", "module": "review", "node_type": "agent",
         "task_id": "TASK-1", "attempt": 1, "pool": "p1", "harness": "claude", "model": "opus",
         "log_path": f"{log_rel}/build_review-1.jsonl"},
        {"ts": "2026-12-09T10:00:04Z", "event": "session_bound", "node_id": "build/review",
         "task_id": "TASK-1", "session_id": "sess-review-1"},
        {"ts": "2026-12-09T10:00:10Z", "event": "node_completed", "node_id": "build/review",
         "task_id": "TASK-1", "tokens": 200, "cost_usd": 0.02, "duration_ms": 6000},
        {"ts": "2026-12-09T10:00:11Z", "event": "node_started", "node_id": "build/commit-message",
         "flow": "build", "step_id": "commit-message", "module": "commit-message", "node_type": "agent",
         "task_id": "TASK-1", "attempt": 1, "pool": "p2", "harness": "agy", "model": "flash",
         "log_path": f"{log_rel}/build_commit-message-1.jsonl"},
        {"ts": "2026-12-09T10:00:12Z", "event": "node_completed", "node_id": "build/commit-message",
         "task_id": "TASK-1", "tokens": 50, "duration_ms": 1000},
        {"ts": "2026-12-09T10:00:13Z", "event": "run_completed", "run_id": RUN_ID, "ok": True},
    ]
    review_log = [
        {"type": "system", "subtype": "init", "model": "claude-opus-test"},
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "skip"}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "git status --porcelain"}}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "git diff tests/"}}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Checking the change and running the tests."}]}},
        {"type": "result", "subtype": "success"},
    ]
    raw_agy = [
        {"event": "raw", "detail": "a" * 120},
    ]
    (run_dir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    (run_dir / "logs" / "build_review-1.jsonl").write_text("".join(json.dumps(e) + "\n" for e in review_log), encoding="utf-8")
    (run_dir / "logs" / "build_commit-message-1.jsonl").write_text("".join(json.dumps(e) + "\n" for e in raw_agy), encoding="utf-8")
    return run_dir


def decode_session_line(line: str) -> str | None:
    """The decoder of the fake adapter the fixture run's `claude` nodes ran on: the session start,
    each tool call with its command and the first text line of each assistant message, and the result."""
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return None
    if ev.get("type") == "system" and ev.get("subtype") == "init":
        return f"session started · {ev.get('model')}"
    if ev.get("type") == "assistant":
        parts = []
        for block in ev["message"].get("content") or []:
            if block.get("type") == "tool_use":
                command = str(block.get("input", {}).get("command") or "").strip()
                parts.append(f"{block['name']}: {command.splitlines()[0]}" if command else block["name"])
            elif block.get("type") == "text" and block["text"].strip():
                parts.append(block["text"].strip().splitlines()[0])
        return " · ".join(parts) or None
    if ev.get("type") == "result":
        return f"result {ev.get('subtype')}"
    return None


@pytest.fixture(autouse=True)
def _fake_adapters():
    """The fixture run's harnesses as fake adapters: `claude` decodes its log, `agy` has no decoder."""
    register_harness("claude", lambda **_: FakeRunnerAdapter("claude", decoder=decode_session_line))
    register_harness("agy", lambda **_: FakeRunnerAdapter("agy"))
    yield
    unregister_harness("claude")
    unregister_harness("agy")


@pytest.fixture
def runs_dir(tmp_path: Path) -> Path:
    runs = tmp_path / "runs"
    _build_synthetic_run(runs)
    return runs


def _tail(runs_dir: Path, *args: str):
    return CliRunner().invoke(app, ["tail", *args, "--runs-dir", str(runs_dir)])


def test_tail_replays_a_completed_run_whole_and_exits(runs_dir: Path) -> None:
    res = _tail(runs_dir, RUN_ID)
    assert res.exit_code == 0, res.output
    lines = res.output.splitlines()

    events = EventJournal(runs_dir / RUN_ID).read_events()
    event_lines = [format_event(ev, runs_dir=runs_dir) for ev in events]
    # every journal event prints once, through format_event, in journal order
    assert [ln for ln in lines if ln in event_lines] == event_lines
    assert lines[-1] == event_lines[-1] and "run_completed" in lines[-1]

    def index(fragment: str) -> int:
        return next(i for i, ln in enumerate(lines) if fragment in ln)

    review_start = index("node_started     build/review")
    review_done = index("node_completed   build/review")
    prefix = "         session          build/review "
    review_session = [ln for ln in lines[review_start:review_done] if " session " in ln[:26]]
    assert all(ln.startswith(prefix) for ln in review_session)
    steps = [ln.removeprefix(prefix) for ln in review_session]
    assert len(steps) == 5  # thinking, rate, tool results and task events are skipped
    assert steps[0] == "session started · claude-opus-test"
    assert steps[1] == "Bash: git status --porcelain"
    assert steps[2].startswith("Bash: git diff tests/")
    assert steps[3] == "Checking the change and running the tests."
    assert steps[4] == "result success"
    # the session lines sit between the node's start (and session binding) and its completion
    assert index("session_bound    build/review") < index("session started · claude-opus-test")
    # build/implement's log is not in the fixture: its node prints without session lines
    implement = lines[index("node_started     build/implement") : index("node_completed   build/implement")]
    assert not any(" session " in ln[:26] for ln in implement)


def _write_run(
    runs_dir: Path, run_id: str, ts: str, *, task: str = "TASK-1", completed: bool = False, node: str | None = None
) -> Path:
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    lines = [
        {"ts": ts, "event": "run_started", "run_id": run_id, "workflow": "wf", "entry": "build", "only_task": task}
    ]
    if node is not None:
        lines.append(
            {
                "ts": ts, "event": "node_started", "node_id": node, "flow": node.split("/")[0],
                "step_id": node.split("/")[-1], "node_type": "agent", "task_id": task,
            }
        )
    if completed:
        lines.append({"ts": ts, "event": "run_completed", "run_id": run_id, "ok": True})
    (run_dir / "events.jsonl").write_text("".join(json.dumps(ln) + "\n" for ln in lines), encoding="utf-8")
    return run_dir


def _record_follow(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    followed: list[Path] = []

    def fake_follow(run_dir: Path, **_: object):
        followed.append(run_dir)
        yield from ()

    monkeypatch.setattr(dopflow.tail, "follow_run", fake_follow)
    return followed


def test_tail_without_argument_and_no_open_run_prints_the_latest_run_whole(runs_dir: Path) -> None:
    _write_run(runs_dir, "20261101T000000Z-00000000", "2026-11-01T00:00:00Z", completed=True)
    res = _tail(runs_dir)
    assert res.exit_code == 0, res.output
    assert RUN_ID in res.output.splitlines()[0]
    assert "workflow=wf" not in res.output
    assert "run_completed" in res.output.splitlines()[-1]


def test_tail_without_argument_follows_the_one_open_run_not_the_run_that_started_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    open_run = _write_run(runs, "20261210-1331-8403", "2026-12-10T13:31:00.100Z", task="TASK-0078")
    _write_run(runs, "20261210-1331-f0c8", "2026-12-10T13:31:00.500Z", task="TASK-0079", completed=True)
    followed = _record_follow(monkeypatch)
    res = _tail(runs)
    assert res.exit_code == 0, res.output
    assert followed == [open_run]


def test_tail_without_argument_and_two_open_runs_lists_them_and_follows_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    _write_run(runs, "20261210-1331-8403", "2026-12-10T13:31:00.100Z", task="TASK-0078", node="build/implement")
    _write_run(runs, "20261210-1331-f0c8", "2026-12-10T13:31:00.500Z", task="TASK-0079")
    _write_run(runs, "20261210-1332-aaaa", "2026-12-10T13:32:00Z", task="TASK-0080", completed=True)
    followed = _record_follow(monkeypatch)
    res = _tail(runs)
    assert res.exit_code == 2
    assert followed == []
    assert "pass a run id" in res.stderr
    assert "20261210-1331-8403  task=TASK-0078  node=build/implement" in res.stderr
    assert "20261210-1331-f0c8  task=TASK-0079  node=—" in res.stderr
    assert "20261210-1332-aaaa" not in res.stderr


def test_while_a_scheduler_runs_only_its_runs_count_as_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    _write_run(runs, "20261209-0900-0001", "2026-12-09T09:00:00Z", task="TASK-0001")  # interrupted earlier
    current = _write_run(runs, "20261210-1331-8403", "2026-12-10T13:31:00Z", task="TASK-0078")
    state = {"pid": os.getpid(), "stopped_at": None, "units": {"TASK-0078": {"run_id": "20261210-1331-8403"}}}
    (runs / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")
    followed = _record_follow(monkeypatch)
    assert _tail(runs).exit_code == 0
    assert followed == [current]

    # a stopped scheduler names no live runs: every run without run_completed counts again
    (runs / "scheduler.json").write_text(json.dumps({**state, "stopped_at": "2026-12-10T14:00:00Z"}))
    res = _tail(runs)
    assert res.exit_code == 2
    assert "20261209-0900-0001" in res.stderr and "20261210-1331-8403" in res.stderr


def test_tail_reports_a_missing_run(runs_dir: Path) -> None:
    assert _tail(runs_dir, "nope").exit_code == 1
    assert _tail(runs_dir.parent / "empty").exit_code == 1


def test_session_of_an_adapter_without_decoder_prints_raw_cut_to_the_terminal(
    runs_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # build/commit-message ran on agy, whose adapter has no decoder
    raw_first = (runs_dir / RUN_ID / "logs" / "build_commit-message-1.jsonl").read_text().splitlines()[0]
    res = _tail(runs_dir, RUN_ID)
    assert f"         session          build/commit-message {raw_first}" in res.output.splitlines()

    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, force_terminal=True, width=80, color_system=None))
    res = _tail(runs_dir, RUN_ID)
    assert res.exit_code == 0
    shown = out.getvalue().splitlines()
    raw = [ln for ln in shown if "build/commit-message {" in ln]
    assert raw and all(len(ln) <= 80 and ln.endswith("…") for ln in raw)
    assert all(len(ln) <= 80 for ln in shown)


def test_follow_run_prints_lines_as_they_arrive_until_run_completed(tmp_path: Path) -> None:
    src = _build_synthetic_run(tmp_path / "src-runs")
    run_dir = tmp_path / "runs" / RUN_ID
    (run_dir / "logs").mkdir(parents=True)
    journal = src.joinpath("events.jsonl").read_text().splitlines(keepends=True)
    review_log = src.joinpath("logs", "build_review-1.jsonl").read_text().splitlines(keepends=True)
    review_at = next(i for i, ln in enumerate(journal) if '"node_started"' in ln and "build/review" in ln)
    done_at = next(i for i, ln in enumerate(journal) if '"node_completed"' in ln and "build/review" in ln)

    # the run so far: up to the review's start, with the first two log lines written
    (run_dir / "events.jsonl").write_text("".join(journal[: review_at + 1]))
    log = run_dir / "logs" / "build_review-1.jsonl"
    log.write_text("".join(review_log[:2]))

    steps = [
        # more session output, and a torn line that waits for its end
        lambda: log.write_text("".join(review_log[:-1]) + review_log[-1][:20]),
        lambda: log.write_text("".join(review_log)),
        # the review ends, the run goes on to its end
        lambda: (run_dir / "events.jsonl").write_text("".join(journal[: done_at + 1])),
        lambda: (run_dir / "events.jsonl").write_text("".join(journal)),
    ]
    seen: list[JournalEvent | SessionLine] = []
    sleeps: list[int] = []

    def sleep(_: float) -> None:
        sleeps.append(len(seen))
        steps.pop(0)()

    decoders = {"claude": decode_session_line}
    seen.extend(follow_run(run_dir, decoder_for=decoders.get, sleep=sleep))

    assert not steps  # followed through every step, ended at run_completed
    assert getattr(seen[-1], "event", None) == "run_completed"
    session = [s.text for s in seen if isinstance(s, SessionLine) and s.node_id == "build/review"]
    assert session[0] == "session started · claude-opus-test"
    assert session[-1].startswith("result success")
    assert len(session) == 5
    # the first two lines printed before the run went on: decoded while the node ran
    assert sleeps[0] >= 1 and isinstance(seen[sleeps[0] - 1], SessionLine)
    completed = next(i for i, s in enumerate(seen) if getattr(s, "event", None) == "node_completed"
                     and getattr(s, "node_id", None) == "build/review")
    last_session = max(i for i, s in enumerate(seen) if isinstance(s, SessionLine) and s.node_id == "build/review")
    assert last_session < completed


def _review_run(tmp_path: Path) -> tuple[Path, list[str], list[str]]:
    src = _build_synthetic_run(tmp_path / "src-runs")
    run_dir = tmp_path / "runs" / RUN_ID
    (run_dir / "logs").mkdir(parents=True)
    journal = src.joinpath("events.jsonl").read_text().splitlines(keepends=True)
    review_log = src.joinpath("logs", "build_review-1.jsonl").read_text().splitlines(keepends=True)
    return run_dir, journal, review_log


def test_a_session_started_again_into_the_same_log_prints_only_its_new_lines(tmp_path: Path) -> None:
    run_dir, journal, review_log = _review_run(tmp_path)
    start = next(ln for ln in journal if '"node_started"' in ln and "build/review" in ln)
    done = next(ln for ln in journal if '"node_completed"' in ln and "build/review" in ln)
    log = run_dir / "logs" / "build_review-1.jsonl"
    # a failed resume: the node journals node_started again with the same log, appended to
    (run_dir / "events.jsonl").write_text(journal[0] + start)
    log.write_text("".join(review_log[:2]))
    steps = [
        lambda: (run_dir / "events.jsonl").write_text(journal[0] + start + start),
        lambda: log.write_text("".join(review_log)),
        lambda: (run_dir / "events.jsonl").write_text(journal[0] + start + start + done + journal[-1]),
    ]
    seen = list(
        follow_run(run_dir, decoder_for={"claude": decode_session_line}.get, sleep=lambda _: steps.pop(0)())
    )
    texts = [s.text for s in seen if isinstance(s, SessionLine)]
    assert len(texts) == 5 and len(set(texts)) == 5
    assert texts[0] == "session started · claude-opus-test"


def test_tail_says_when_a_run_without_run_completed_goes_quiet(tmp_path: Path) -> None:
    run_dir, journal, _ = _review_run(tmp_path)
    (run_dir / "events.jsonl").write_text(journal[0])
    now = [0.0]
    seen: list[object] = []

    def sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] == 30:  # the run goes on after a quiet stretch, then ends
            (run_dir / "events.jsonl").write_text(journal[0] + journal[1])
        if now[0] == 60:
            (run_dir / "events.jsonl").write_text(journal[0] + journal[1] + journal[-1])

    seen.extend(
        follow_run(run_dir, decoder_for=lambda _: None, poll_seconds=1, quiet_seconds=10, sleep=sleep,
                   clock=lambda: now[0])
    )
    quiet = [s for s in seen if isinstance(s, Quiet)]
    assert [q.seconds for q in quiet] == [10, 10]  # once per quiet stretch, not once per poll
    assert getattr(seen[-1], "event", None) == "run_completed"


def test_tail_cli_prints_the_quiet_hint_on_stderr(runs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_follow(run_dir: Path, **_: object):
        yield Quiet(120)

    monkeypatch.setattr(dopflow.tail, "follow_run", fake_follow)
    res = CliRunner().invoke(app, ["tail", RUN_ID, "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0
    assert "the run may be interrupted" in res.stderr and "dop resume" in res.stderr


def test_a_session_log_is_read_from_the_run_directory_not_from_the_working_directory(
    runs_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal names a session log relative to where `dop run` ran; another file at that
    path in the current directory must not stand in for the run's own log."""
    elsewhere = tmp_path / "elsewhere"
    stray = elsewhere / ".dopflow" / "runs" / RUN_ID / "logs" / "build_review-1.jsonl"
    stray.parent.mkdir(parents=True)
    stray.write_text('{"type":"system","subtype":"init","model":"stray-model"}\n', encoding="utf-8")
    monkeypatch.chdir(elsewhere)
    res = _tail(runs_dir, RUN_ID)
    assert res.exit_code == 0, res.output
    assert "stray-model" not in res.output
    assert "session started · claude-opus-test" in res.output


def test_an_exec_node_log_is_no_session(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "20261210-1500-aaaa"
    journal = EventJournal(run_dir)
    (run_dir / "logs").mkdir(parents=True)
    (run_dir / "logs" / "build_gate-1.log").write_text("[stdout] 3 passed\n[stderr] warning\n")
    journal.append(RunStartedEvent(run_id=journal.run_id, workflow="w", entry="build"))
    journal.append(
        NodeStartedEvent(
            node_id="build/gate", flow="build", step_id="gate", node_type="exec", log_path="logs/build_gate-1.log"
        )
    )
    journal.append(NodeCompletedEvent(node_id="build/gate"))
    journal.append(RunCompletedEvent(run_id=journal.run_id, ok=True))
    seen = list(follow_run(run_dir, decoder_for=lambda _: None, sleep=lambda _: None))
    assert not [s for s in seen if isinstance(s, SessionLine)]


def _resumed_run(tmp_path: Path) -> tuple[Path, list[str]]:
    """A run that failed, got a board write made up later, and was resumed to a second end."""
    run_dir, journal, review_log = _review_run(tmp_path)
    (run_dir / "logs" / "build_review-1.jsonl").write_text("".join(review_log))
    failed = journal[-1].replace('"ok": true', '"ok": false')
    late = next(ln for ln in journal if '"node_completed"' in ln and "build/review" in ln)
    resumed = journal[0].replace('"resumed": false', '"resumed": true')
    return run_dir, [*journal[:-1], failed, late, resumed, journal[-1]]


def test_tail_of_a_resumed_run_goes_past_the_earlier_run_completed(tmp_path: Path) -> None:
    run_dir, journal = _resumed_run(tmp_path)
    (run_dir / "events.jsonl").write_text("".join(journal))
    seen = list(follow_run(run_dir, decoder_for=lambda _: None, sleep=lambda _: pytest.fail("not done")))
    events = [getattr(s, "event", None) for s in seen if not isinstance(s, SessionLine)]
    assert len(events) == len(journal)
    assert [getattr(s, "ok", None) for s in seen if getattr(s, "event", None) == "run_completed"] == [False, True]
    assert getattr(seen[-1], "event", None) == "run_completed"


def test_tail_follows_a_resumed_run_until_its_new_run_completed(tmp_path: Path) -> None:
    run_dir, journal = _resumed_run(tmp_path)
    (run_dir / "events.jsonl").write_text("".join(journal[:-1]))  # resumed and running
    steps = [lambda: (run_dir / "events.jsonl").write_text("".join(journal))]
    seen = list(follow_run(run_dir, decoder_for=lambda _: None, sleep=lambda _: steps.pop(0)()))
    assert not steps
    assert getattr(seen[-1], "ok", None) is True


@pytest.mark.parametrize(
    ("number", "may"),
    [
        (errno.EACCES, True),
        (errno.EIO, True),
        (errno.ESTALE, True),
        (errno.ENOTCONN, True),
        (errno.ELOOP, True),
        (errno.ENOENT, False),
        (errno.ENOTDIR, False),
        (errno.ENAMETOOLONG, False),
    ],
    ids=lambda v: errno.errorcode[v] if type(v) is int else None,
)
def test_only_a_path_that_nothing_lies_at_is_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, number: int, may: bool
) -> None:
    def stat(self: Path, *, follow_symlinks: bool = True) -> Any:
        raise OSError(number, os.strerror(number))

    with monkeypatch.context() as patch:  # pytest's own clean-up stats paths
        patch.setattr(Path, "stat", stat)
        found = may_be_file(tmp_path / "x")
    assert found is may


def test_an_absolute_journaled_log_that_cannot_be_examined_is_the_log(tmp_path: Path) -> None:
    (tmp_path / "loop").symlink_to("loop")
    journaled = tmp_path / "loop" / "build_review-1.jsonl"

    assert session_log_path(tmp_path / "run", str(journaled)) == journaled
