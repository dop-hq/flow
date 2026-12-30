"""Tests for .claude/skills/evaluate-wave/scripts/collect.py."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from types import ModuleType

import pytest

from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    PoolStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    UnitRunStartedEvent,
)
from dopflow.report import build_report

REPO_ROOT = Path(__file__).resolve().parents[1]
COLLECT_PATH = REPO_ROOT / ".claude" / "skills" / "evaluate-wave" / "scripts" / "collect.py"


def _load_collector() -> ModuleType:
    spec = importlib.util.spec_from_file_location("evaluate_wave_collect", COLLECT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_sample_run(runs_dir: Path, run_id: str = "20261210-1906-3891") -> Path:
    run_dir = runs_dir / run_id
    (run_dir / "logs").mkdir(parents=True)
    events = [
        {
            "ts": "2026-12-10T19:06:52.000000Z",
            "event": "run_started",
            "run_id": run_id,
            "workflow": "dopflow-dev",
            "entry": "build",
            "only_task": "TASK-0043",
            "resumed": False,
        },
        {
            "ts": "2026-12-10T19:06:53.000000Z",
            "event": "node_started",
            "node_id": "build/implement",
            "flow": "build",
            "step_id": "implement",
            "module": "implement",
            "node_type": "agent",
            "task_id": "TASK-0043",
            "attempt": 1,
            "account": "claude-sub",
            "harness": "claude",
            "model": "sonnet",
        },
        {
            "ts": "2026-12-10T19:07:53.000000Z",
            "event": "node_completed",
            "node_id": "build/implement",
            "task_id": "TASK-0043",
            "tokens": 1000,
            "cached_tokens": 800,
            "cost_usd": 0.25,
            "duration_ms": 60000,
            "denials": 0,
            "model": "claude-sonnet-5-5",
            "outputs": {},
        },
        {
            "ts": "2026-12-10T19:07:54.000000Z",
            "event": "node_started",
            "node_id": "build/commit-message",
            "flow": "build",
            "step_id": "commit-message",
            "module": "commit-message",
            "node_type": "agent",
            "task_id": "TASK-0043",
            "attempt": 1,
            "account": "agy-gemini",
            "harness": "agy",
            "model": "gemini-4-neon-low",
        },
        {
            "ts": "2026-12-10T19:08:04.000000Z",
            "event": "node_completed",
            "node_id": "build/commit-message",
            "task_id": "TASK-0043",
            "tokens": 250,
            "cached_tokens": 100,
            "duration_ms": 10000,
            "denials": 0,
            "model": "gemini-4-neon-low",
            "outputs": {},
        },
        {
            "ts": "2026-12-10T19:08:05.000000Z",
            "event": "edge_taken",
            "node_id": "build/review",
            "task_id": "TASK-0043",
            "flow": "build",
            "step_id": "review",
            "edge": "on_findings",
            "target": "implement",
            "count": 1,
        },
        {
            "ts": "2026-12-10T19:08:06.000000Z",
            "event": "loop_ended",
            "node_id": "build/review",
            "task_id": "TASK-0043",
            "flow": "build",
            "step_id": "review",
            "attempt": 1,
            "outcome": "pass",
            "reason": "no_blocking",
            "open_findings": [{"severity": "low", "file": "src/a.py", "line": 10}],
        },
        {
            "ts": "2026-12-10T19:08:07.000000Z",
            "event": "residual_note_posted",
            "task_id": "TASK-0043",
            "count": 2,
        },
        {
            "ts": "2026-12-10T19:08:08.000000Z",
            "event": "open_human_criteria",
            "task_id": "TASK-0043",
            "items": ["ac #2"],
        },
        {
            "ts": "2026-12-10T19:08:10.000000Z",
            "event": "run_completed",
            "run_id": run_id,
            "ok": True,
        },
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )
    return run_dir


def test_collector_totals_match_dop_report(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run_dir = _write_sample_run(runs_dir)

    report = build_report(EventJournal(run_dir))
    collected = collect.collect_run(run_dir, REPO_ROOT, {})
    agg = collect.summary([collected], REPO_ROOT)

    assert collected["only_task"] == "TASK-0043"
    assert len(collected["tasks"]) == 1
    task = collected["tasks"][0]

    assert task["tokens"]["total"] == report["tokens"]["total"]
    assert task["tokens"]["cached"] == report["tokens"]["cached"]
    assert task["tokens"]["cache_share"] == report["tokens"]["cache_share"]
    assert agg["tokens_total"] == report["tokens"]["total"]
    assert agg["tokens_cache_share"] == report["tokens"]["cache_share"]

    assert task["edges_taken"] == [
        {"run_id": "20261210-1906-3891", "node": "build/review", "edge": "on_findings", "target": "implement", "count": 1}
    ]
    assert task["attempts"][0]["run_id"] == "20261210-1906-3891"
    assert task["open_findings_at_end"] == {
        "build/review": [{"severity": "low", "file": "src/a.py", "line": 10}]
    }
    assert task["residual_notes_posted"] == 2
    assert len(task["open_human_criteria"]) == 1


def test_collector_routes_name_account_not_pool(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run_dir = _write_sample_run(runs_dir)

    collected = collect.collect_run(run_dir, REPO_ROOT, {})
    routes = collected["tasks"][0]["routes"]

    assert routes == [
        "build/commit-message: agy/gemini-4-neon-low via agy-gemini",
        "build/implement: claude/sonnet via claude-sub",
    ]


def test_collector_reads_pre_rename_journal_fields(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run_dir = runs_dir / "20261209-1200-aaaa"
    (run_dir / "logs").mkdir(parents=True)
    events = [
        {
            "ts": "2026-12-09T12:00:00.000000Z",
            "event": "run_started",
            "run_id": "20261209-1200-aaaa",
            "workflow": "dopflow-dev",
            "entry": "build",
            "only_unit": "TASK-0010",
            "resumed": False,
        },
        {
            "ts": "2026-12-09T12:00:01.000000Z",
            "event": "node_started",
            "node_id": "build/implement",
            "flow": "build",
            "step_id": "implement",
            "module": "implement",
            "node_type": "agent",
            "unit_id": "TASK-0010",
            "attempt": 1,
            "pool": "claude-sub",
            "harness": "claude",
            "model": "sonnet",
        },
        {
            "ts": "2026-12-09T12:01:01.000000Z",
            "event": "node_completed",
            "node_id": "build/implement",
            "unit_id": "TASK-0010",
            "tokens": 500,
            "cached_tokens": 300,
            "cost_usd": 0.1,
            "duration_ms": 60000,
            "denials": 0,
            "model": "claude-sonnet-5-5",
            "outputs": {},
        },
        {
            "ts": "2026-12-09T12:01:02.000000Z",
            "event": "edge_taken",
            "node_id": "build/review",
            "unit_id": "TASK-0010",
            "flow": "build",
            "step_id": "review",
            "edge": "on_findings",
            "target": "implement",
            "count": 1,
        },
        {
            "ts": "2026-12-09T12:01:03.000000Z",
            "event": "loop_ended",
            "node_id": "build/review",
            "unit_id": "TASK-0010",
            "flow": "build",
            "step_id": "review",
            "attempt": 1,
            "outcome": "pass",
            "reason": "no_blocking",
            "open_findings": [{"severity": "low", "file": "src/b.py", "line": 4}],
        },
        {
            "ts": "2026-12-09T12:01:04.000000Z",
            "event": "residual_note_posted",
            "unit_id": "TASK-0010",
            "count": 1,
        },
        {
            "ts": "2026-12-09T12:01:05.000000Z",
            "event": "open_human_criteria",
            "unit_id": "TASK-0010",
            "items": ["ac #1"],
        },
        {
            "ts": "2026-12-09T12:01:06.000000Z",
            "event": "run_completed",
            "run_id": "20261209-1200-aaaa",
            "ok": True,
        },
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )

    report = build_report(EventJournal(run_dir))
    collected = collect.collect_run(run_dir, REPO_ROOT, {})
    task = collected["tasks"][0]

    assert collected["only_task"] == "TASK-0010"
    assert task["tokens"]["total"] == report["tokens"]["total"] == 500
    assert task["tokens"]["cached"] == report["tokens"]["cached"] == 300
    assert task["routes"] == ["build/implement: claude/sonnet via claude-sub"]
    assert task["edges_taken"] == [
        {"run_id": "20261209-1200-aaaa", "node": "build/review", "edge": "on_findings", "target": "implement", "count": 1}
    ]
    assert task["attempts"][0]["run_id"] == "20261209-1200-aaaa"
    assert task["open_findings_at_end"] == {
        "build/review": [{"severity": "low", "file": "src/b.py", "line": 4}]
    }
    assert task["residual_notes_posted"] == 1
    assert len(task["open_human_criteria"]) == 1


def test_collect_run_tolerates_journal_without_run_started(tmp_path: Path) -> None:
    collect = _load_collector()
    run_dir = tmp_path / "20261214-2104-76e3"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-12-14T21:04:06.329467Z",
                "event": "board_transition",
                "task_id": "TASK-0148",
                "task_event": "start",
                "status": "in_progress",
                "labels_added": [],
                "labels_removed": [],
                "ok": False,
                "error": "backlog task edit TASK-0148 failed",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    collected = collect.collect_run(run_dir, REPO_ROOT, {})
    assert collected["run_id"] == "20261214-2104-76e3"
    assert collected["start"] is None
    assert collected["missing_run_started"] is True
    assert collected["tasks"][0]["commit"] is None

    normal_dir = _write_sample_run(tmp_path, "20261214-2105-0001")
    normal = collect.collect_run(normal_dir, REPO_ROOT, {})
    agg = collect.summary([collected, normal], REPO_ROOT)
    assert agg["workflows"] == ["dopflow-dev"]
    assert agg["incomplete_runs"] == ["20261214-2104-76e3"]


def test_message_comparison_ignores_trailer_block() -> None:
    collect = _load_collector()
    agent = "Fix the thing\n\nWhy it matters.\n"
    committed = (
        "Fix the thing\n\nWhy it matters.\n\n"
        "Task: TASK-0001\nDopflow-Run: 20261210-2119-0d5f\nJoke: Why did the commit cross the road?\n"
        "Co-Authored-By: Someone <x@example.com>\n"
    )
    assert collect._norm(agent, "TASK-0001") == collect._norm(committed, "TASK-0001")
    assert collect._norm("Fix\n\nOther body.\n", "TASK-0001") != collect._norm(committed, "TASK-0001")


def test_quoted_git_push_is_no_push_command() -> None:
    collect = _load_collector()
    quoted = [
        "sed -i 's/git push origin main/git push origin HEAD/' docs/x.md",
        'echo "then git push origin HEAD"',
        "cat > f.md <<'EOF2'\nrun\ngit push origin HEAD\nEOF2",
    ]
    for cmd in quoted:
        assert not collect.is_push(cmd), cmd
    assert collect.is_push("git push origin HEAD")
    assert collect.is_push("cd x && git -C repo push")


def test_bash_redirects_and_copies_outside_lane_are_writes_outside_the_lane(tmp_path: Path) -> None:
    collect = _load_collector()
    lane = "/home/u/p/.dopflow/worktrees/lane-TASK-1"
    assert collect.bash_write_targets("echo hi > /tmp/msg.txt") == ["/tmp/msg.txt"]
    assert collect.bash_write_targets("git diff >> '/tmp/fix.patch'") == ["/tmp/fix.patch"]
    assert collect.bash_write_targets("cp a.txt /tmp/x/b.txt") == ["/tmp/x/b.txt"]
    assert collect.bash_write_targets("echo hi | tee /tmp/t.txt") == ["/tmp/t.txt"]
    assert collect.bash_write_targets(f"echo hi > {lane}/a.txt && cp a {lane}/b") == []
    assert collect.bash_write_targets('echo hi > "$TMPDIR/a" 2>/dev/null; ls > /dev/null') == []
    assert collect.bash_write_targets("cat > f.md <<'EOF'\nsee > /tmp/doc\nEOF") == []
    assert collect.bash_write_targets("""\"$DOP_BIN\" output r '[{"body":"ran echo hi > /tmp/msg.txt"}]'""") == []
    assert collect.bash_write_targets("git commit -m 'fix: a > /tmp/b'") == []
    assert collect.bash_write_targets('grep -n "> /tmp/x" f') == []
    assert collect.bash_write_targets("cp a.txt /tmp/b.txt 2>&1") == ["/tmp/b.txt"]
    assert collect.bash_write_targets("cp a.txt /tmp/b.txt 2>/dev/null") == ["/tmp/b.txt"]
    assert collect.bash_write_targets("cp a.txt /tmp/b.txt > /dev/null") == ["/tmp/b.txt"]
    assert collect.bash_write_targets("ls &> /tmp/out.txt") == ["/tmp/out.txt"]
    assert collect.bash_write_targets('echo hi > "/tmp/q.txt"') == ["/tmp/q.txt"]

    run_dir = tmp_path / "20261212-0000-aaaa"
    (run_dir / "logs").mkdir(parents=True)
    entry = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "echo x > /tmp/ptytest.py"}}]},
    }
    (run_dir / "logs" / "build_review-1.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")
    found = collect.scan_logs(run_dir, {"review": "read-only"}, {"build/review": "review"})
    assert [w["path"] for w in found["writes_outside_lane"]] == ["/tmp/ptytest.py"]
    assert [w["path"] for w in found["writes_by_read_only_nodes"]] == ["/tmp/ptytest.py"]

def test_bash_write_targets_see_heredoc_headers_comments_and_less_common_forms(tmp_path: Path) -> None:
    collect = _load_collector()
    assert collect.bash_write_targets("cat <<'EOF' > /tmp/msg.txt\nbody > /tmp/doc\nEOF\ngit commit -F /tmp/msg.txt") == ["/tmp/msg.txt"]
    assert collect.bash_write_targets("git diff > /tmp/fix.patch && \"$DOP_BIN\" output s -") == ["/tmp/fix.patch"]
    assert collect.bash_write_targets("if true; then cp a /tmp/b; fi") == ["/tmp/b"]
    assert collect.bash_write_targets("time cp a /tmp/b") == ["/tmp/b"]
    assert collect.bash_write_targets("X=1 cp a /tmp/b") == ["/tmp/b"]
    assert collect.bash_write_targets("find . -exec cp {} /tmp/x \\;") == ["/tmp/x"]
    assert collect.bash_write_targets("cp -t /tmp/dst a b") == ["/tmp/dst"]
    assert collect.bash_write_targets("cp a /tmp/b # note") == ["/tmp/b"]
    assert collect.bash_write_targets("cp a /tmp/b </dev/null") == ["/tmp/b"]
    assert collect.bash_write_targets("(cd x; cp a /tmp/b)") == ["/tmp/b"]
    assert collect.bash_write_targets("echo a >| /tmp/a; echo b>/tmp/c; ls >& /tmp/log") == ["/tmp/a", "/tmp/c", "/tmp/log"]
    assert collect.bash_write_targets("echo a # > /tmp/not") == []

    own = ("/r/.dopflow/runs/20261212-0000-aaaa/", "/r/.dopflow/worktrees/lane-TASK-1/")
    assert collect.bash_write_targets("echo a > /r/.dopflow/runs/20261212-0000-aaaa/tmp/x", own) == []
    assert collect.bash_write_targets("echo a > /r/.dopflow/worktrees/lane-TASK-1/f", own) == []
    assert collect.bash_write_targets("echo a > /r/.dopflow/worktrees/lane-TASK-2/f", own) == ["/r/.dopflow/worktrees/lane-TASK-2/f"]


@pytest.mark.parametrize("runtime, lanes", [(".dopflow", "worktrees"), ("work", "lanes")])
def test_scan_logs_counts_writes_into_a_sibling_lane_and_treats_the_run_directory_as_inside(
    tmp_path: Path, runtime: str, lanes: str
) -> None:
    collect = _load_collector()
    runs = tmp_path / runtime / "runs"
    run_dir = runs / "20261212-0000-aaaa"
    (run_dir / "logs").mkdir(parents=True)
    (run_dir / "events.jsonl").write_text(json.dumps({"event": "lane_release", "lane": "lane-TASK-1"}) + "\n", encoding="utf-8")
    own = str(tmp_path / runtime / lanes / "lane-TASK-1" / "a.py")
    other = str(tmp_path / runtime / lanes / "lane-TASK-2" / "a.py")
    scratch = str(run_dir / "tmp" / "build_implement-1" / "s.txt")
    calls = [("Write", {"file_path": p}) for p in (own, other, scratch)]
    entry = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": n, "input": i} for n, i in calls]}}
    (run_dir / "logs" / "build_implement-1.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")
    found = collect.scan_logs(run_dir, {}, {})
    assert [w["path"] for w in found["writes_outside_lane"]] == [other]


@pytest.mark.parametrize("completed", [True, False])
def test_collector_counts_only_unit_tasks_of_a_wave(tmp_path: Path, completed: bool) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    wave_id, unit_id = "20261211-0900-aaaa", "20261211-0901-bbbb"
    unit = EventJournal(_write_sample_run(runs_dir, unit_id))
    wave = EventJournal(runs_dir / wave_id)
    wave.append(RunStartedEvent(run_id=wave_id, workflow="w", entry="wave", wave_units=["TASK-0043"]))
    wave.append(PoolStartedEvent(node_id="wave/lanes", units=["TASK-0043"]))
    wave.append(UnitRunStartedEvent(node_id="wave/lanes", unit="TASK-0043", run_id=unit.run_id, lane="l"))
    wave.append(
        BoardTransitionEvent(
            task_id="TASK-0043", task_event="start", status="x", labels_added=[], labels_removed=[], ok=True
        )
    )
    wave.append(NodeStartedEvent(node_id="wave/gate", step_id="gate", flow="wave", task_id=wave_id, node_type="exec"))
    if completed:
        wave.append(NodeCompletedEvent(node_id="wave/gate", task_id=wave_id, node_type="exec", cost_usd=0.5))
        wave.append(RunCompletedEvent(run_id=wave_id, workflow="w", ok=True))

    runs = [collect.collect_run(runs_dir / i, REPO_ROOT, {}) for i in (wave_id, unit_id)]
    agg = collect.summary(runs, REPO_ROOT)

    assert runs[0]["tasks"] == [] and [t["task"] for t in runs[0]["wave_steps"]] == [wave_id]
    assert agg["tasks"] == 1
    assert agg["outcomes"] == {"completed": 1}
    assert agg["review_rounds_histogram"] == {"0": 1}
    assert agg["cost_total_usd"] == (0.5 if completed else 0)


@pytest.mark.parametrize(
    ("unit_spans", "expected"),
    [
        ([(1, 2), (3, 4), (5, 6)], 1),
        ([(1, 5), (2, 6), (3, 7)], 3),
    ],
    ids=["sequential", "overlapping"],
)
@pytest.mark.parametrize("wave_has_steps", [True, False])
def test_max_parallel_runs_leaves_out_the_wave_run(
    tmp_path: Path, unit_spans: list[tuple[int, int]], expected: int, wave_has_steps: bool
) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"

    def at(minute: int) -> str:
        return f"2026-12-11T09:{minute:02d}:00+00:00"

    wave_id = "20261211-0900-aaaa"
    units = [f"TASK-{n}" for n in range(1, len(unit_spans) + 1)]
    wave = EventJournal(runs_dir / wave_id)
    wave.append(RunStartedEvent(run_id=wave_id, workflow="w", entry="wave", wave_units=units, ts=at(0)))
    if wave_has_steps:
        wave.append(NodeStartedEvent(node_id="wave/gate", step_id="gate", flow="wave", task_id=wave_id, node_type="exec"))
        wave.append(NodeCompletedEvent(node_id="wave/gate", task_id=wave_id, node_type="exec"))
    wave.append(RunCompletedEvent(run_id=wave_id, workflow="w", ok=True, ts=at(10)))
    ids = [wave_id]
    for n, (start, end) in enumerate(unit_spans):
        run_id = f"20261211-090{n + 1}-bbbb"
        unit = EventJournal(runs_dir / run_id)
        unit.append(
            RunStartedEvent(
                run_id=run_id, workflow="w", entry="build", only_task=units[n], wave_run=wave_id, ts=at(start)
            )
        )
        unit.append(RunCompletedEvent(run_id=run_id, workflow="w", ok=True, ts=at(end)))
        ids.append(run_id)

    runs = [collect.collect_run(runs_dir / i, REPO_ROOT, {}) for i in ids]

    assert collect.summary(runs, REPO_ROOT)["max_parallel_runs"] == expected


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(
        ["git", *args], cwd=repo, env=full_env, capture_output=True, text=True, check=True
    ).stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(
        repo,
        "commit",
        "-m",
        "init",
        env={
            "GIT_AUTHOR_DATE": "2026-12-17T20:00:00Z",
            "GIT_COMMITTER_DATE": "2026-12-17T20:00:00Z",
        },
    )
    return repo


def _commit_file(repo: Path, name: str, content: str, message: str, date: str) -> str:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(
        repo,
        "commit",
        "-m",
        message,
        env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
    )
    return _git(repo, "rev-parse", "HEAD")


def test_run_commit_prefers_dopflow_trailer_over_operator_commit_in_window(tmp_path: Path) -> None:
    collect = _load_collector()
    repo = _init_repo(tmp_path)
    # Operator commit inside the run window that mentions TASK-0095 but has no Dopflow trailer
    _commit_file(
        repo,
        "board.txt",
        "ready\n",
        "Ready fourteen tasks for the overnight wave\n\nTASK-0095 and TASK-0261 get tier:standard.",
        "2026-12-17T23:32:30Z",
    )
    # The unit's own commit carrying the Dopflow trailer
    unit_sha = _commit_file(
        repo,
        "feature.py",
        "x = 1\n",
        "Allow account model entries to set session effort\n\n"
        "Dopflow: TASK-0095 | 20261217-2331-84f7 | Works-on: every machine",
        "2026-12-17T23:45:24Z",
    )

    found = collect.run_commit(
        repo,
        "TASK-0095",
        "2026-12-17T23:31:00Z",
        "2026-12-17T23:50:00Z",
        run_id="20261217-2331-84f7",
    )
    assert found is not None
    assert found["sha"] == unit_sha[:12]
    assert found["landed"] is True

    # End-to-end: collect_run passes the run id to run_commit and picks the trailer commit
    run_id = "20261217-2331-84f7"
    run_dir = tmp_path / "runs" / run_id
    (run_dir / "logs").mkdir(parents=True)
    evs = [
        {
            "ts": "2026-12-17T23:31:00.000000Z",
            "event": "run_started",
            "run_id": run_id,
            "workflow": "dopflow-dev",
            "entry": "build",
            "only_task": "TASK-0095",
            "resumed": False,
        },
        {
            "ts": "2026-12-17T23:31:05.000000Z",
            "event": "node_started",
            "node_id": "build/implement",
            "flow": "build",
            "step_id": "implement",
            "module": "implement",
            "node_type": "agent",
            "task_id": "TASK-0095",
            "attempt": 1,
        },
        {
            "ts": "2026-12-17T23:45:00.000000Z",
            "event": "node_completed",
            "node_id": "build/implement",
            "task_id": "TASK-0095",
            "duration_ms": 1000,
            "cost_usd": 0.1,
            "outputs": {},
        },
        {
            "ts": "2026-12-17T23:50:00.000000Z",
            "event": "run_completed",
            "run_id": run_id,
            "ok": True,
        },
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8"
    )
    collected = collect.collect_run(run_dir, repo, {})
    assert collected["tasks"][0]["commit"]["sha"] == unit_sha[:12]


def test_run_commit_prefers_branch_trailer_and_restricts_date_fallback_to_untrailered_commits(
    tmp_path: Path,
) -> None:
    collect = _load_collector()
    repo = _init_repo(tmp_path)
    # Operator commit on main inside the window (no trailer)
    _commit_file(
        repo,
        "board.txt",
        "ready\n",
        "Ready tasks\n\nTASK-0095 queued.",
        "2026-12-17T23:32:30Z",
    )
    # Unlanded branch commit with the matching Dopflow trailer
    _git(repo, "checkout", "-b", "lane-TASK-0095")
    branch_sha = _commit_file(
        repo,
        "feature.py",
        "x = 1\n",
        "Implement feature\n\nDopflow: TASK-0095 | 20261217-2331-84f7 | Approved",
        "2026-12-17T23:45:24Z",
    )
    _git(repo, "checkout", "main")

    found = collect.run_commit(
        repo,
        "TASK-0095",
        "2026-12-17T23:31:00Z",
        "2026-12-17T23:50:00Z",
        run_id="20261217-2331-84f7",
    )
    assert found is not None
    assert found["sha"] == branch_sha[:12]
    assert found["landed"] is False

    # A commit carrying a Dopflow trailer for another run must NOT be matched by author-date fallback
    _commit_file(
        repo,
        "other.py",
        "y = 2\n",
        "Other run commit\n\nDopflow: TASK-0096 | 20261218-0100-aaaa | Approved",
        "2026-12-18T01:05:00Z",
    )
    assert (
        collect.run_commit(
            repo,
            "TASK-0096",
            "2026-12-18T01:00:00Z",
            "2026-12-18T01:10:00Z",
            run_id="20261218-0100-bbbb",
        )
        is None
    )

    # A legacy commit without any Dopflow trailer still matches by author date
    legacy_sha = _commit_file(
        repo,
        "legacy.py",
        "z = 3\n",
        "Legacy commit for TASK-0097",
        "2026-12-18T02:05:00Z",
    )
    legacy = collect.run_commit(
        repo,
        "TASK-0097",
        "2026-12-18T02:00:00Z",
        "2026-12-18T02:10:00Z",
        run_id="20261218-0200-cccc",
    )
    assert legacy is not None
    assert legacy["sha"] == legacy_sha[:12]


def test_quoted_redirect_in_dop_output_is_no_write_while_real_redirect_still_counts(
    tmp_path: Path,
) -> None:
    collect = _load_collector()
    dop_output_cmd = (
        '"$DOP_BIN" output review.findings '
        '\'[{"id":"F1","summary":"doesn\'\\\'\'t parse <run>/<task>/<node>#<attempt>"}]\''
    )
    assert collect.bash_write_targets(dop_output_cmd) == []
    assert collect.bash_write_targets('echo "she said \\"a > /tmp/x\\""') == []
    assert collect.bash_write_targets(r"echo a \> /tmp/x") == []
    assert collect.bash_write_targets("echo $'don\\'t > /tmp/x'") == []
    assert collect.bash_write_targets('cat <<< "a > /tmp/x"') == []
    assert collect.bash_write_targets(f"{dop_output_cmd} > /tmp/out.txt") == ["/tmp/out.txt"]

    run_dir = tmp_path / "20261218-0223-59ef"
    (run_dir / "logs").mkdir(parents=True)
    entry = {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": dop_output_cmd}}]
        },
    }
    (run_dir / "logs" / "build_review-3.jsonl").write_text(
        json.dumps(entry) + "\n", encoding="utf-8"
    )
    found = collect.scan_logs(run_dir, {"review": "read-only"}, {"build/review": "review"})
    assert found["writes_outside_lane"] == []
    assert found["writes_by_read_only_nodes"] == []


def test_agent_message_uses_last_commit_message_including_resolve_reword(tmp_path: Path) -> None:
    collect = _load_collector()
    repo = _init_repo(tmp_path)
    run_id = "20261222-1146-1232"
    unit = "TASK-0277"
    initial_msg = "Initial commit message\n\nBefore resolve reword.\n"
    resolved_msg = "Resolved commit message\n\nAfter resolve reword.\n"

    _commit_file(
        repo,
        "feature.py",
        "x = 1\n",
        f"{resolved_msg}\nDopflow: {unit} | {run_id} | Works-on: every machine",
        "2026-12-22T12:13:05Z",
    )

    run_dir = tmp_path / "runs" / run_id
    (run_dir / "logs").mkdir(parents=True)
    for node_dir, msg, mtime in (
        (f"build_commit-message-{unit}-1", initial_msg, 1000),
        (f"resolve_lane-commit-message-{unit}-1", resolved_msg, 2000),
    ):
        out_dir = run_dir / "outputs" / node_dir
        out_dir.mkdir(parents=True)
        out_file = out_dir / "commit.message.json"
        out_file.write_text(json.dumps(msg), encoding="utf-8")
        os.utime(out_file, (mtime, mtime))

    evs = [
        {
            "ts": "2026-12-22T11:46:00.000000Z",
            "event": "run_started",
            "run_id": run_id,
            "workflow": "dopflow-dev",
            "entry": "build",
            "only_task": unit,
            "resumed": False,
        },
        {
            "ts": "2026-12-22T12:03:53.000000Z",
            "event": "node_completed",
            "node_id": "build/commit-message",
            "task_id": unit,
            "duration_ms": 1000,
            "cost_usd": 0.05,
            "outputs": {"commit.message": initial_msg},
        },
        {
            "ts": "2026-12-22T12:13:02.000000Z",
            "event": "node_completed",
            "node_id": "resolve/lane-commit-message",
            "task_id": unit,
            "duration_ms": 1000,
            "cost_usd": 0.05,
            "outputs": {"commit.message": resolved_msg},
        },
        {
            "ts": "2026-12-22T12:13:10.000000Z",
            "event": "run_completed",
            "run_id": run_id,
            "ok": True,
        },
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8"
    )

    assert collect.agent_message(run_dir) == resolved_msg
    collected = collect.collect_run(run_dir, repo, {})
    commit = collected["tasks"][0]["commit"]
    assert commit["message_amended"] is False


def test_agent_message_prefers_journal_order_over_filename_order(tmp_path: Path) -> None:
    collect = _load_collector()
    run_dir = tmp_path / "runs" / "20261222-1200-aaaa"
    (run_dir / "logs").mkdir(parents=True)
    # Earlier node name sorts after later node name alphabetically
    evs = [
        {
            "ts": "2026-12-22T12:01:00.000000Z",
            "event": "node_completed",
            "node_id": "z-early/commit-message",
            "task_id": "TASK-0314",
            "outputs": {"commit.message": "Early message\n"},
        },
        {
            "ts": "2026-12-22T12:02:00.000000Z",
            "event": "node_completed",
            "node_id": "a-late/lane-commit-message",
            "task_id": "TASK-0314",
            "outputs": {"commit.message": "Late message\n"},
        },
    ]
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in evs) + "\n", encoding="utf-8"
    )
    assert collect.agent_message(run_dir, unit="TASK-0314") == "Late message\n"


def test_candidate_fixes_excludes_commits_from_unrelated_branch(tmp_path: Path) -> None:
    collect = _load_collector()
    repo = _init_repo(tmp_path)

    # Create wave branch where the unit commit lands
    _git(repo, "checkout", "-b", "wave/20261222-1043-7943")
    unit_sha = _commit_file(
        repo,
        "feature.py",
        "x = 1\n",
        "Implement feature\n\nDopflow: TASK-0277 | 20261222-1146-1232 | Approved",
        "2026-12-22T12:13:00Z",
    )
    follow_up_sha = _commit_file(
        repo,
        "follow_up.py",
        "y = 2\n",
        "Follow-up tweak on wave branch",
        "2026-12-22T12:20:00Z",
    )

    # Switch HEAD to an unrelated branch with its own commit inside the follow-up window
    _git(repo, "checkout", "main")
    _git(repo, "checkout", "-b", "feat/route-after-account")
    unrelated_sha = _commit_file(
        repo,
        "unrelated.py",
        "z = 3\n",
        "Add route after: branches",
        "2026-12-22T12:15:00Z",
    )

    found = collect.run_commit(
        repo,
        "TASK-0277",
        "2026-12-22T11:46:00Z",
        "2026-12-22T12:14:00Z",
        run_id="20261222-1146-1232",
    )
    assert found is not None
    assert found["sha"] == unit_sha[:12]
    assert found["landed"] is False
    candidate_shas = [c["sha"] for c in found["followed_by"]["candidate_fixes"]]
    assert not any(unrelated_sha.startswith(s) for s in candidate_shas)
    assert any(follow_up_sha.startswith(s) for s in candidate_shas)

    # Direct call to commits_until_done when HEAD is on an unrelated branch must not leak HEAD commits
    direct = collect.commits_until_done(repo, unit_sha, "TASK-0277")
    assert direct == {"done_commit": None, "candidate_fixes": []}


def test_run_commit_ignores_detached_head_line_when_picking_follow_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collect = _load_collector()
    repo = _init_repo(tmp_path)

    _git(repo, "checkout", "-b", "wave/20261222-1043-7943")
    unit_sha = _commit_file(
        repo,
        "feature.py",
        "x = 1\n",
        "Implement feature\n\nDopflow: TASK-0277 | 20261222-1146-1232 | Approved",
        "2026-12-22T12:13:00Z",
    )
    follow_up_sha = _commit_file(
        repo,
        "follow_up.py",
        "y = 2\n",
        "Follow-up tweak on wave branch",
        "2026-12-22T12:20:00Z",
    )
    _git(repo, "checkout", "main")

    # Simulate git branch --contains reporting a detached HEAD line before the real branch
    real_sh = collect.sh

    def fake_sh(*cmd: str, cwd: Path) -> str:
        if cmd[:3] == ("git", "branch", "--contains"):
            return f"(HEAD detached at {unit_sha[:7]})\nwave/20261222-1043-7943\n"
        return real_sh(*cmd, cwd=cwd)

    monkeypatch.setattr(collect, "sh", fake_sh)
    found = collect.run_commit(
        repo,
        "TASK-0277",
        "2026-12-22T11:46:00Z",
        "2026-12-22T12:14:00Z",
        run_id="20261222-1146-1232",
    )
    assert found is not None
    assert found["landed"] is False
    candidate_shas = [c["sha"] for c in found["followed_by"]["candidate_fixes"]]
    assert any(follow_up_sha.startswith(s) for s in candidate_shas)


def _costed_run(runs_dir: Path, run_id: str, costs: list[tuple[float | None, float | None]]) -> Path:
    """A run of TASK-1 with one agent node per `(cost_usd, cost_usd_estimated)` pair."""
    journal = EventJournal(runs_dir / run_id)
    journal.append(RunStartedEvent(run_id=run_id, workflow="w", entry="build", only_task="TASK-1"))
    for i, (cost, estimate) in enumerate(costs):
        node = f"build/n{i}"
        journal.append(NodeStartedEvent(node_id=node, flow="build", step_id=f"n{i}", node_type="agent", task_id="TASK-1"))
        journal.append(SessionBoundEvent(node_id=node, task_id="TASK-1", session_id=f"s-{i}"))
        journal.append(
            NodeCompletedEvent(node_id=node, task_id="TASK-1", cost_usd=cost, cost_usd_estimated=estimate)
        )
    journal.append(RunCompletedEvent(run_id=run_id, workflow="w", ok=True))
    return journal.run_dir


def test_collector_reports_estimated_and_unknown_costs(tmp_path: Path) -> None:
    collect = _load_collector()
    run_dir = _costed_run(tmp_path / "runs", "20261223-0900-aaaa", [(None, 0.3), (None, None)])

    run = collect.collect_run(run_dir, REPO_ROOT, {})
    task = run["tasks"][0]
    assert (task["cost_usd"], task["cost_usd_estimated"], task["cost_unknown"]) == (None, 0.3, ["build/n1"])
    assert task["cost_by_node"] == {}
    assert task["cost_by_node_estimated"] == {"build/n0": 0.3}
    assert (run["cost_usd"], run["cost_usd_estimated"], run["cost_unknown_nodes"]) == (None, 0.3, 1)

    agg = collect.summary([run], REPO_ROOT)
    assert (agg["cost_total_usd"], agg["cost_total_usd_estimated"], agg["cost_unknown_nodes"]) == (None, 0.3, 1)
    # the per-task figures count both kinds of cost and say how much of it is estimated
    assert (agg["cost_mean_usd"], agg["cost_range_usd"], agg["cost_estimated_share"]) == (0.3, [0.3, 0.3], 1.0)
    assert agg["cost_share_by_module"] == {"n0": 1.0}


def test_collector_keeps_measured_and_estimated_totals_apart(tmp_path: Path) -> None:
    collect = _load_collector()
    run_dir = _costed_run(tmp_path / "runs", "20261223-0900-aaaa", [(0.1, None), (None, 0.3)])

    agg = collect.summary([collect.collect_run(run_dir, REPO_ROOT, {})], REPO_ROOT)

    assert (agg["cost_total_usd"], agg["cost_total_usd_estimated"]) == (0.1, 0.3)
    assert (agg["cost_mean_usd"], agg["cost_estimated_share"]) == (0.4, 0.75)


def test_collector_reports_a_wholly_unknown_cost_as_null(tmp_path: Path) -> None:
    collect = _load_collector()
    run_dir = _costed_run(tmp_path / "runs", "20261223-0900-aaaa", [(None, None)])

    agg = collect.summary([collect.collect_run(run_dir, REPO_ROOT, {})], REPO_ROOT)

    assert (agg["cost_total_usd"], agg["cost_total_usd_estimated"], agg["cost_mean_usd"]) == (None, None, None)
    assert (agg["cost_range_usd"], agg["cost_estimated_share"], agg["cost_unknown_nodes"]) == ([], None, 1)


def _gated_run(runs_dir: Path, run_id: str, *, hour: int, gate_usd: float | None = 0.5, task: str = "TASK-1") -> Path:
    """A run with an agent node from minute 0 to 10 of `hour` and an exec gate from minute 10 to 20."""
    journal = EventJournal(runs_dir / run_id)
    journal.append(RunStartedEvent(run_id=run_id, workflow="w", entry="build", only_task=task))
    journal.append(NodeStartedEvent(node_id="build/fix", flow="build", step_id="fix", node_type="agent", task_id=task))
    journal.append(SessionBoundEvent(node_id="build/fix", task_id=task, session_id=f"s-{run_id}"))
    journal.append(NodeCompletedEvent(node_id="build/fix", task_id=task, cost_usd=2.0))
    journal.append(NodeStartedEvent(node_id="build/gate", flow="build", step_id="gate", node_type="exec", task_id=task))
    journal.append(NodeCompletedEvent(node_id="build/gate", task_id=task, cost_usd=gate_usd))
    journal.append(RunCompletedEvent(run_id=run_id, workflow="w", ok=True))
    path = journal.run_dir / "events.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for line, minute in zip(lines, (0, 0, 0, 10, 10, 20, 20), strict=True):
        line["ts"] = f"2026-12-23T{hour:02d}:{minute:02d}:00.000000Z"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return journal.run_dir


def _remote(run_id: str, start: str, target: str | None = "spot", **fields: object) -> dict[str, object]:
    began = datetime.fromisoformat(f"2026-12-23T{start}:00+00:00").timestamp()
    return {
        "run_id": run_id, "task_id": "TASK-1", "target": target, "backend": target and f"{target}-backend",
        "started_at": began, "ended_at": began + 120, "duration_seconds": 120.0, "command_seconds": 90.0,
        "cost_usd": 0.25, **fields,
    }


def _history(tmp_path: Path, *rows: dict[str, object]) -> Path:
    path = tmp_path / "runs-history.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_collector_lists_runner_cost_and_minutes_per_target_apart_from_the_agents(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run = collect.collect_run(_gated_run(runs_dir, "20261223-0900-aaaa", hour=9), REPO_ROOT, {})
    history = _history(
        tmp_path,
        _remote("a", "09:11"),
        _remote("b", "09:14", "reserve", duration_seconds=60.0, command_seconds=None),
        _remote("in-the-agent-session", "09:05", cost_usd=0.1),
        _remote("local", "09:12", None),
        _remote("other-task", "09:12", task_id="TASK-2"),
        _remote("no-task", "09:12", task_id=None),
        _remote("later", "09:40"),
    )

    collect.attach_runners([run], runs_dir, collect.read_remote_runs(history))
    agg = collect.summary([run], REPO_ROOT)

    assert agg["runners"] == {
        "runs": 3,
        "cost_usd": 0.6,
        "minutes": 5.0,
        "command_minutes": None,
        "runs_without_cost": 0,
        "started_by_agents": {"runs": 1, "cost_usd": 0.1},
        "by_target": {
            "reserve": {"backend": "reserve-backend", "runs": 1, "cost_usd": 0.25, "minutes": 1.0, "command_minutes": None, "runs_without_cost": 0},
            "spot": {"backend": "spot-backend", "runs": 2, "cost_usd": 0.35, "minutes": 4.0, "command_minutes": 3.0, "runs_without_cost": 0},
        },
    }
    assert run["tasks"][0]["runners"] == run["runners"] == agg["runners"]
    # the journal's total holds the gate's cost, the agents' figure does not
    assert (agg["cost_total_usd"], agg["cost_exec_journaled_usd"], agg["cost_agents_usd"]) == (2.5, 0.5, 2.0)
    assert agg["cost_with_runners_usd"] == 2.6


def test_collector_counts_an_estimated_runner_cost_of_the_journal_once(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run_dir = _gated_run(runs_dir, "20261223-0900-aaaa", hour=9)
    path = run_dir / "events.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    # the gate's 0.5: 0.3 of it estimated
    lines[5]["runs"] = [{"target": "spot", "cost_usd": 0.3, "cost_source": "estimated"}]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    run = collect.collect_run(run_dir, REPO_ROOT, {})

    collect.attach_runners([run], runs_dir, collect.read_remote_runs(_history(tmp_path, _remote("a", "09:11"))))
    agg = collect.summary([run], REPO_ROOT)

    assert (agg["cost_total_usd"], agg["cost_total_usd_estimated"]) == (2.2, 0.3)
    assert (agg["cost_exec_journaled_usd"], agg["cost_exec_journaled_usd_estimated"]) == (0.2, 0.3)
    assert (agg["cost_agents_usd"], agg["cost_agents_usd_estimated"]) == (2.0, 0.0)
    assert agg["cost_with_runners_usd"] == 2.25


def test_collector_counts_a_remote_run_once_for_the_attempt_that_started_last(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    first = _gated_run(runs_dir, "20261223-0900-aaaa", hour=9)
    second = _gated_run(runs_dir, "20261223-0905-bbbb", hour=9)
    # the second run's gate starts while the first one's is still open
    path = second / "events.jsonl"
    path.write_text(path.read_text(encoding="utf-8").replace("T09:10:", "T09:15:"), encoding="utf-8")
    runs = [collect.collect_run(d, REPO_ROOT, {}) for d in (first, second)]

    collect.attach_runners(runs, runs_dir, collect.read_remote_runs(_history(tmp_path, _remote("a", "09:16"))))

    assert [r["runners"]["runs"] for r in runs] == [0, 1]
    assert collect.summary(runs, REPO_ROOT)["runners"]["runs"] == 1


def test_collector_counts_the_remote_run_of_an_attempt_a_resume_cut_off(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run_dir = _gated_run(runs_dir, "20261223-0900-aaaa", hour=9)
    path = run_dir / "events.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    resumed = [lines[0], lines[4], lines[5], lines[6]]
    resumed = [line.replace("T09:", "T10:") for line in resumed]
    path.write_text("\n".join([*lines[:5], *resumed]) + "\n", encoding="utf-8")
    run = collect.collect_run(run_dir, REPO_ROOT, {})

    collect.attach_runners([run], runs_dir, collect.read_remote_runs(_history(tmp_path, _remote("a", "09:11"))))

    assert run["runners"]["runs"] == 1


def test_collector_names_remote_runs_with_no_cost_and_skips_unreadable_lines(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run = collect.collect_run(_gated_run(runs_dir, "20261223-0900-aaaa", hour=9), REPO_ROOT, {})
    history = _history(tmp_path, _remote("cancelled", "09:11", cost_usd=0.0))
    with history.open("a", encoding="utf-8") as fh:
        fh.write('cut off {"run_id"\n[]\n{"target": "spot"}\n')

    collect.attach_runners([run], runs_dir, collect.read_remote_runs(history))

    assert (run["runners"]["runs"], run["runners"]["runs_without_cost"], run["runners"]["cost_usd"]) == (1, 1, 0)


def test_collector_reports_runners_as_null_without_a_burst_history(tmp_path: Path) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    run = collect.collect_run(_gated_run(runs_dir, "20261223-0900-aaaa", hour=9), REPO_ROOT, {})

    remote = collect.read_remote_runs(tmp_path / "missing.jsonl")
    collect.attach_runners([run], runs_dir, remote)
    agg = collect.summary([run], REPO_ROOT)

    assert remote is None
    assert (run["runners"], agg["runners"], agg["cost_with_runners_usd"]) == (None, None, None)
    assert agg["cost_agents_usd"] == 2.0


def test_burst_history_lies_in_the_cache_directory_dop_burst_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collect = _load_collector()
    monkeypatch.setenv("DOP_BURST_CACHE_DIR", str(tmp_path))
    assert collect.burst_history() == tmp_path / "runs-history.jsonl"
    monkeypatch.delenv("DOP_BURST_CACHE_DIR")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert collect.burst_history() == tmp_path / "home/.cache/dop/burst/runs-history.jsonl"


def test_collector_fails_when_dop_report_fails(tmp_path: Path) -> None:
    collect = _load_collector()
    run_dir = _costed_run(tmp_path / "runs", "20261223-0900-aaaa", [(0.1, None)])
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("not json\n{}\n")

    with pytest.raises(SystemExit, match=r"dop report 20261223-0900-aaaa .*exit"):
        collect.collect_run(run_dir, REPO_ROOT, {})


def test_collector_has_no_top_task_share_without_a_known_task_cost(tmp_path: Path) -> None:
    collect = _load_collector()
    run_dir = _costed_run(tmp_path / "runs", "20261223-0900-aaaa", [(None, None)])
    run = collect.collect_run(run_dir, REPO_ROOT, {})
    step = {**run["tasks"][0], "cost_usd": 0.5, "cost_usd_estimated": 0, "cost_unknown": []}

    agg = collect.summary([{**run, "wave_steps": [step]}], REPO_ROOT)

    assert (agg["cost_total_usd"], agg["cost_top_task_share"], agg["cost_range_usd"]) == (0.5, None, [])


@pytest.mark.parametrize("option", ["--after", "--until"])
@pytest.mark.parametrize("bad_id", ["20261223", "yesterday", ""])
def test_collector_refuses_an_unreadable_after_or_until_run_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    option: str,
    bad_id: str,
) -> None:
    collect = _load_collector()
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    monkeypatch.setattr(
        "sys.argv",
        ["collect.py", "--runs-dir", str(runs_dir), option, bad_id],
    )
    with pytest.raises(SystemExit) as exc:
        collect.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert option in err
    assert "is no run id" in err
    if bad_id:
        assert bad_id in err
