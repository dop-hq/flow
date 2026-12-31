"""`dop report`: a read-only summary of a recorded run directory."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.journal import (
    BoardTransitionEvent,
    EdgeTakenEvent,
    EventJournal,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    PassEndedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
)
from dopflow.protocols import TaskPark
from dopflow.report import build_report, render_report

runner = CliRunner()
NO_RUNNERS = {
    "runs": 0, "duration_ms": 0, "minutes": 0.0, "cost_usd": 0.0, "cost_usd_estimated": 0.0, "runs_without_cost": 0,
    "runs_without_duration": 0, "untargeted": {"cost_usd": 0.0, "cost_usd_estimated": 0.0}, "by_target": {},
}


def _record(runs: Path, run_id: str, *, git: Path | None = None) -> Path:
    run_dir = runs / run_id
    j = EventJournal(run_dir)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))
    findings = [{"severity": "high"}, {"severity": "low"}, {"severity": "low"}]
    # a resumed session: each attempt journals its delta of the session's cumulative cost
    for node, attempt, dur, cost, outputs in [
        ("implement", 1, 1000, 0.40, {}),
        ("review", 1, 500, 1.0, {"review.findings": findings,
                                 "review.criteria": [{"kind": "ac", "index": 1, "met": True}]}),
        ("implement", 2, 2000, 0.30, {}),
        ("review", 2, 400, 1.0, {"review.findings": [], "review.criteria": [{"kind": "ac", "index": 1, "met": True}]}),
    ]:
        j.append(NodeStartedEvent(node_id=node, flow="build", step_id=node, module=node, node_type="agent",
                                  task_id="T-1", attempt=attempt))
        if node == "implement":
            j.append(SessionBoundEvent(node_id=node, task_id="T-1", session_id="s-impl"))
        j.append(NodeCompletedEvent(node_id=node, task_id="T-1", duration_ms=dur, outputs=outputs,
                                    cost_usd=cost))
        if node == "review" and attempt == 1:
            j.append(EdgeTakenEvent(node_id="review", task_id="T-1", flow="build", step_id="review",
                                          edge="on_findings", target="implement", count=1))
    j.append(LoopEndedEvent(node_id="review", task_id="T-1", flow="build", step_id="review", attempt=2,
                            reason="no_blocking", outcome="pass"))
    if git is not None:
        j.append(NodeStartedEvent(node_id="commit", flow="build", step_id="commit", module="commit",
                                  node_type="exec", task_id="T-1", ts="2026-01-01T00:00:09Z"))
        j.append(NodeCompletedEvent(node_id="commit", task_id="T-1", duration_ms=10, ts="2026-01-01T00:00:11Z"))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=4000))
    return run_dir


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and ".git/" not in str(p)}


def _git_repo(repo: Path) -> list[str]:
    repo.mkdir()
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
    for msg, date in [("Title", "2026-01-01T00:00:10Z"), ("chore(board): T-1 Done", "2026-01-01T00:05:00Z")]:
        env = {**os.environ, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
        subprocess.run([*git, *ident, "commit", "-q", "--allow-empty", "-m", msg, "--trailer", "Task:T-1"], check=True, env=env)
    (repo / ".backlog").mkdir()
    (repo / ".backlog" / "t-1.md").write_text("board\n")
    return git


def test_report_summarizes_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _git_repo(repo)
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa", git=repo)
    res = runner.invoke(app, ["report", "20260101T000000Z-aaaaaaaa", "--runs-dir", str(runs),
                              "--repo", str(repo), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    task = data["tasks"][0]
    assert task["task"] == "T-1" and data["outcome"] == "completed"
    assert task["duration_ms"]["total"] == 1000 + 500 + 2000 + 400 + 10
    assert [a["attempt"] for a in task["duration_ms"]["attempts"]][:4] == [1, 1, 2, 2]
    assert [r["by_severity"] for r in task["review_rounds"]] == [
        {"high": 1, "medium": 0, "low": 2},
        {"high": 0, "medium": 0, "low": 0},
    ]
    # one loop state per node: the edge after round 1 is superseded by the end after round 2
    assert [(d["node"], d["decision"], d["reason"]) for d in task["loop_decisions"]] == [
        ("review", "loop_ended", "no_blocking")
    ]
    assert task["criteria_checked"] == ["ac #1"]
    assert task["commit"]["subject"] == "Title"  # not the later board commit naming T-1
    text = runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo)])
    assert "review rounds" in text.output and "loop ended: no_blocking" in text.output
    assert "commit:" in text.output and "implement: $0.7000" in text.output


def _rebased_run(tmp_path: Path, *, land: bool) -> tuple[Path, Path, str, str]:
    """A run whose commit node journaled the lane HEAD, its land flow (with `land`) the base HEAD;
    the lane commit was rebased after the run, so its committer date is outside the node's window."""
    repo = tmp_path / "repo"
    git = _git_repo(repo)
    ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
    later = {**os.environ, "GIT_COMMITTER_DATE": "2026-03-01T00:00:00Z", "GIT_AUTHOR_DATE": "2026-01-01T00:00:10Z"}
    subprocess.run([*git, *ident, "commit", "-q", "--allow-empty", "-m", "Lane change", "--trailer", "Task:T-1"],
                   check=True, env=later)
    lane = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    landed = "f" * 40
    runs = tmp_path / "runs"
    j = EventJournal(runs / "20260101T000000Z-bbbbbbbb")
    j.append(RunStartedEvent(run_id="20260101T000000Z-bbbbbbbb", workflow="wf", entry="build", only_task="T-1"))
    j.append(NodeStartedEvent(node_id="build/commit-with-message", flow="build", step_id="commit-with-message",
                              module="commit-with-message", node_type="exec", task_id="T-1",
                              ts="2026-01-01T00:00:09Z"))
    j.append(NodeCompletedEvent(node_id="build/commit-with-message", task_id="T-1", head=lane,
                                ts="2026-01-01T00:00:11Z"))
    if land:
        j.append(NodeStartedEvent(node_id="land/rebase", flow="land", step_id="rebase", module="rebase",
                                  node_type="exec", task_id="T-1"))
        j.append(NodeCompletedEvent(node_id="land/rebase", task_id="T-1", head="e" * 40))
        j.append(NodeStartedEvent(node_id="land/merge", flow="land", step_id="merge", module="merge",
                                  node_type="exec", task_id="T-1"))
        j.append(NodeCompletedEvent(node_id="land/merge", task_id="T-1", base_head=landed))
    j.append(RunCompletedEvent(run_id="20260101T000000Z-bbbbbbbb", ok=True, duration_ms=10))
    return repo, runs, lane, landed


def test_report_takes_a_rebased_commit_and_its_landed_sha_from_the_journal(tmp_path: Path) -> None:
    repo, runs, lane, landed = _rebased_run(tmp_path, land=True)
    res = runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo), "--json"])
    assert res.exit_code == 0, res.output
    commit = json.loads(res.output)["tasks"][0]["commit"]
    # the time window finds nothing: the commit's committer date lies outside it
    assert commit == {"sha": lane, "subject": "Lane change", "landed_sha": landed, "size": None}
    text = runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo)]).output
    assert f"commit: {lane[:12]} Lane change · landed {landed[:12]}" in text


def test_report_of_a_run_that_did_not_land_shows_the_lane_sha_only(tmp_path: Path) -> None:
    repo, runs, lane, _ = _rebased_run(tmp_path, land=False)
    res = runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo), "--json"])
    assert json.loads(res.output)["tasks"][0]["commit"] == {"sha": lane, "subject": "Lane change", "landed_sha": None, "size": None}
    text = runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo)]).output
    assert f"commit: {lane[:12]} Lane change\n" in text + "\n" and "landed" not in text


def test_older_journal_without_heads_falls_back_to_the_time_window(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git = _git_repo(repo)
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa", git=repo)
    first = subprocess.run([*git, "rev-list", "--max-parents=0", "HEAD"], check=True, capture_output=True,
                           text=True).stdout.strip()
    res = runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo), "--json"])
    assert json.loads(res.output)["tasks"][0]["commit"] == {"sha": first, "subject": "Title", "landed_sha": None, "size": None}


def test_cost_counts_resumed_session_once(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa")
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["tasks"][0]["cost_usd"]["nodes"] == {"implement": 0.7}
    assert data["cost_usd"] == 0.7


def test_cost_comes_from_the_journal_not_from_session_logs(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_dir = _record(runs, "20260101T000000Z-aaaaaaaa")
    logs = run_dir / "logs"
    logs.mkdir()
    # a claude stream log naming another total for the same session is not read
    (logs / "implement-2.jsonl").write_text(json.dumps({"type": "result", "session_id": "s-impl",
                                                        "total_cost_usd": 9.0}) + "\n")
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["tasks"][0]["cost_usd"]["nodes"] == {"implement": 0.7}


def test_interrupted_session_shows_the_cost_its_ended_attempts_journaled(tmp_path: Path) -> None:
    """A session cut off before its result event journals no cost for that attempt: the report shows
    the cost of its earlier attempts, and a session with no ended attempt an unknown cost."""
    runs = tmp_path / "runs"
    j = EventJournal(runs / "20260101T000000Z-aaaaaaaa")
    j.append(RunStartedEvent(run_id="20260101T000000Z-aaaaaaaa", workflow="wf", entry="build", only_task="T-1"))
    for attempt in (1, 2):
        j.append(NodeStartedEvent(node_id="implement", flow="build", step_id="implement", module="implement",
                                  node_type="agent", task_id="T-1", attempt=attempt))
        if attempt == 1:
            j.append(SessionBoundEvent(node_id="implement", task_id="T-1", session_id="s-impl"))
            j.append(NodeCompletedEvent(node_id="implement", task_id="T-1", duration_ms=10, cost_usd=0.4))
    # attempt 2 resumed s-impl and was cut off; the review session was cut off in its first attempt
    j.append(NodeStartedEvent(node_id="review", flow="build", step_id="review", module="review",
                              node_type="agent", task_id="T-1", attempt=1))
    j.append(SessionBoundEvent(node_id="review", task_id="T-1", session_id="s-review"))
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["outcome"] == "interrupted"
    assert data["tasks"][0]["cost_usd"] == {"nodes": {"implement": 0.4}, "total": 0.4, "estimated": {}, "estimated_total": 0, "unknown": ["review"]}


def test_latest_run_by_default_and_json_matches_text_data(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa")
    _record(runs, "20260102T000000Z-bbbbbbbb")
    latest = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    named = json.loads(runner.invoke(app, ["report", "20260102T000000Z-bbbbbbbb", "--runs-dir", str(runs),
                                           "--json"]).output)
    assert latest["run_id"] == "20260102T000000Z-bbbbbbbb" == named["run_id"]
    assert runner.invoke(app, ["report", "nope", "--runs-dir", str(runs)]).exit_code == 1


def test_failed_run_checks_no_criteria(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_dir = _record(runs, "20260101T000000Z-aaaaaaaa")
    lines = (run_dir / "events.jsonl").read_text().splitlines()
    lines[-1] = RunCompletedEvent(run_id="x", ok=False, error="boom").model_dump_json(exclude_none=True)
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n")
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["outcome"] == "failed" and data["tasks"][0]["criteria_checked"] == []


def _git_state(repo: Path) -> tuple[str, str, str]:
    def out(*a: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout

    return out("status", "--porcelain"), out("for-each-ref"), out("rev-parse", "HEAD")


def test_report_writes_nothing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _git_repo(repo)
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa", git=repo)
    before, git_before = _snapshot(tmp_path), _git_state(repo)
    for args in ([], ["--json"]):
        assert runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo), *args]).exit_code == 0
    assert _snapshot(tmp_path) == before  # run directory and .backlog/ unchanged
    assert _git_state(repo) == git_before


def test_rounds_of_every_findings_output_are_reported(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_id = "20260101T000000Z-bbbbbbbb"
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))
    for node, outputs in [
        ("review", {"review.findings": [{"severity": "low"}]}),
        ("security-review", {"security.findings": [{"severity": "high"}, {"severity": "medium"}]}),
    ]:
        j.append(NodeStartedEvent(node_id=node, flow="build", step_id=node, module=node, node_type="agent",
                                  task_id="T-1", attempt=1))
        j.append(NodeCompletedEvent(node_id=node, task_id="T-1", duration_ms=10, outputs=outputs))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=20))
    res = runner.invoke(app, ["report", run_id, "--runs-dir", str(runs), "--repo", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    rounds = json.loads(res.output)["tasks"][0]["review_rounds"]
    assert [(r["node"], r["key"], r["findings"]) for r in rounds] == [
        ("review", "review.findings", 1),
        ("security-review", "security.findings", 2),
    ]


def test_report_shows_the_last_board_transition(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    j = EventJournal(_record(runs, "20260101T000000Z-aaaaaaaa"))
    j.append(BoardTransitionEvent(task_id="T-1", task_event="start", status="in_progress"))
    j.append(BoardTransitionEvent(task_id="T-1", task_event="failure", status="blocked",
                                  labels_added=["needs-human"], ok=False, error="no blocked status"))
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["tasks"][0]["last_transition"] == {
        "event": "failure", "status": "blocked", "labels_added": ["needs-human"], "labels_removed": [],
        "ok": False, "error": "no blocked status",
    }
    text = runner.invoke(app, ["report", "--runs-dir", str(runs)]).output
    assert "last transition: failure -> blocked (labels +needs-human) · write failed: no blocked status" in text


def test_journal_without_board_transitions_reports_as_before(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _record(runs, "20260101T000000Z-aaaaaaaa")
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["tasks"][0]["last_transition"] is None
    assert data["outcome"] == "completed" and data["tasks"][0]["task"] == "T-1"
    assert "last transition: —" in runner.invoke(app, ["report", "--runs-dir", str(runs)]).output


def _routed_run(runs: Path, run_id: str, *, tokens: int, cached: int) -> None:
    """One task, one agent node on account `sub` with `tokens`/`cached` tokens, one exec node."""
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))
    j.append(NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", module="implement",
                              node_type="agent", task_id="T-1", account="sub", harness="claude", model="opus"))
    j.append(SessionBoundEvent(node_id="build/implement", task_id="T-1", session_id=f"s-{run_id}"))
    j.append(NodeCompletedEvent(node_id="build/implement", task_id="T-1", tokens=tokens, cached_tokens=cached,
                                cost_usd=0.5, duration_ms=1000, model="claude-opus-5-5"))
    j.append(NodeStartedEvent(node_id="build/review", flow="build", step_id="review", module="review",
                              node_type="agent", task_id="T-1"))
    j.append(NodeCompletedEvent(node_id="build/review", task_id="T-1", duration_ms=500,
                                outputs={"review.findings": [{"severity": "low"}]}))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=2000))


def test_several_runs_and_since_print_a_total_row(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _routed_run(runs, "20260101T000000Z-aaaaaaaa", tokens=100, cached=80)
    _routed_run(runs, "20260102T000000Z-bbbbbbbb", tokens=300, cached=120)
    _routed_run(runs, "20260103T000000Z-cccccccc", tokens=600, cached=600)
    named = runner.invoke(app, ["report", "20260101T000000Z-aaaaaaaa", "20260102T000000Z-bbbbbbbb",
                                "--runs-dir", str(runs), "--json"])
    assert named.exit_code == 0, named.output
    data = json.loads(named.output)
    assert [r["run_id"] for r in data["runs"]] == ["20260101T000000Z-aaaaaaaa", "20260102T000000Z-bbbbbbbb"]
    assert data["total"] == {
        "runs": 2, "tasks": 2, "failed": 0, "parked": 0, "cost_usd": 1.0, "cost_usd_estimated": 0, "cost_unknown_nodes": 0, "overcounted_attempts": 0, "duration_ms": 4000, "review_rounds": 2, "open_findings": 2,
        "agent_cost_usd": 1.0, "agent_cost_usd_estimated": 0, "runners": NO_RUNNERS,
        "tokens": {"total": 400, "cached": 200, "cache_share": 0.5},
    }
    since = json.loads(runner.invoke(app, ["report", "--since", "20260102T000000Z-bbbbbbbb",
                                           "--runs-dir", str(runs), "--json"]).output)
    assert [r["run_id"] for r in since["runs"]] == ["20260102T000000Z-bbbbbbbb", "20260103T000000Z-cccccccc"]
    assert since["total"]["tokens"] == {"total": 900, "cached": 720, "cache_share": 0.8}
    text = runner.invoke(app, ["report", "--since", "20260101T000000Z-aaaaaaaa", "--runs-dir", str(runs)]).output
    assert text.count("\nRun ") == 2 and text.startswith("Run 20260101T000000Z-aaaaaaaa")
    assert text.rstrip().splitlines()[-1] == (
        "Total · 3 runs · 3 tasks · 0 failed · 0 parked · 6.0s · $1.5000 · tokens 1000 (cached 800, 80.0%)"
        " · 3 review rounds · 3 open findings"
    )
    assert runner.invoke(app, ["report", "--since", "20270101T000000Z", "--runs-dir", str(runs)]).exit_code == 1
    assert runner.invoke(app, ["report", "20260101T000000Z-aaaaaaaa", "nope", "--runs-dir", str(runs)]).exit_code == 1


def test_json_shape_is_flat_for_one_run_id_and_runs_total_for_several_or_since(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    a, b = "20260101T000000Z-aaaaaaaa", "20260102T000000Z-bbbbbbbb"
    _routed_run(runs, a, tokens=100, cached=0)
    _routed_run(runs, b, tokens=100, cached=0)

    def report(*args: str) -> dict:
        res = runner.invoke(app, ["report", *args, "--runs-dir", str(runs), "--json"])
        assert res.exit_code == 0, res.output
        return json.loads(res.output)

    assert report(a)["run_id"] == a and "runs" not in report(a)
    # a run id given twice counts once: one run, the flat shape
    assert report(a, a) == report(a)
    several = report(a, b, a)
    assert [r["run_id"] for r in several["runs"]] == [a, b] and several["total"]["runs"] == 2
    # --since keeps {runs, total} even when one run matches
    since = report("--since", b)
    assert [r["run_id"] for r in since["runs"]] == [b] and since["total"]["runs"] == 1


def test_node_without_findings_keys_that_passed_again_has_no_loop_state(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_id = "20260101T000000Z-aaaaaaaa"
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))
    for attempt, ok in [(1, False), (2, True)]:
        j.append(NodeStartedEvent(node_id="build/gate", flow="build", step_id="gate", module="gate",
                                  node_type="exec", task_id="T-1", attempt=attempt))
        if ok:
            j.append(NodeCompletedEvent(node_id="build/gate", task_id="T-1", duration_ms=10))
        else:
            j.append(NodeFailedEvent(node_id="build/gate", task_id="T-1", error="tests failed", duration_ms=10))
            j.append(EdgeTakenEvent(node_id="build/gate", task_id="T-1", flow="build", step_id="gate",
                                          edge="on_fail", target="implement", count=1))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=20))
    task = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)["tasks"][0]
    assert task["loop_decisions"] == []
    assert "on_fail" not in runner.invoke(app, ["report", "--runs-dir", str(runs)]).output


def test_commit_lane_sha_comes_from_the_last_completion_after_a_failed_attempt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    git = _git_repo(repo)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    runs = tmp_path / "runs"
    run_id = "20260101T000000Z-aaaaaaaa"
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))
    j.append(NodeStartedEvent(node_id="build/commit", flow="build", step_id="commit", module="commit",
                              node_type="exec", task_id="T-1", attempt=1))
    j.append(NodeFailedEvent(node_id="build/commit", task_id="T-1", error="hook failed"))
    j.append(NodeStartedEvent(node_id="build/commit", flow="build", step_id="commit", module="commit",
                              node_type="exec", task_id="T-1", attempt=2))
    j.append(NodeCompletedEvent(node_id="build/commit", task_id="T-1", head=head))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=20))
    res = runner.invoke(app, ["report", "--runs-dir", str(runs), "--repo", str(repo), "--json"])
    commit = json.loads(res.output)["tasks"][0]["commit"]
    assert commit == {"sha": head, "subject": "chore(board): T-1 Done", "landed_sha": None, "size": None}


def test_report_shows_tokens_cache_share_and_route_per_node(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _routed_run(runs, "20260101T000000Z-aaaaaaaa", tokens=1000, cached=900)
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    task = data["tasks"][0]
    assert task["tokens"] == {"total": 1000, "cached": 900, "cache_share": 0.9}
    assert data["tokens"] == task["tokens"]
    assert task["nodes"]["build/implement"] == {
        "harness": "claude", "model": "claude-opus-5-5", "requested_model": "opus", "account": "sub",
        "tokens": 1000, "cached_tokens": 900,
    }
    assert task["nodes"]["build/review"]["harness"] is None
    text = runner.invoke(app, ["report", "--runs-dir", str(runs)]).output
    assert "  tokens 1000 (cached 900, 90.0%)" in text
    assert "    build/implement: claude · sub:claude-opus-5-5 · tokens 1000 (cached 900, 90.0%)" in text


def _task_0001_run(runs: Path, run_id: str) -> None:
    """The sequence of TASK-0001 in run 20261209T192312Z-8121d765: review ends its loop with one open
    low finding, security-review sends the task back, and the second round of both is clean."""
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1"))

    def node(name: str, attempt: int, outputs: dict) -> None:
        j.append(NodeStartedEvent(node_id=f"build/{name}", flow="build", step_id=name, module=name,
                                  node_type="agent", task_id="T-1", attempt=attempt))
        j.append(NodeCompletedEvent(node_id=f"build/{name}", task_id="T-1", duration_ms=10, outputs=outputs))

    for attempt in (1, 2):
        node("implement", attempt, {})
        clean = attempt == 2
        node("review", attempt, {"review.findings": [] if clean else [{"severity": "low"}]})
        if not clean:
            j.append(LoopEndedEvent(node_id="build/review", task_id="T-1", flow="build", step_id="review",
                                    attempt=1, reason="no_blocking", outcome="pass",
                                    open_findings=[{"severity": "low"}]))
        node("security-review", attempt, {"security.findings": [] if clean else [{"severity": "medium"}]})
        if not clean:
            j.append(EdgeTakenEvent(node_id="build/security-review", task_id="T-1", flow="build",
                                          step_id="security-review", edge="on_findings", target="implement",
                                          count=1))
    j.append(RunCompletedEvent(run_id=run_id, ok=True, duration_ms=100))


def test_rounds_are_numbered_per_findings_key(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _task_0001_run(runs, "20260101T000000Z-aaaaaaaa")
    task = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)["tasks"][0]
    assert [(r["key"], r["round"]) for r in task["review_rounds"]] == [
        ("review.findings", 1), ("security.findings", 1), ("review.findings", 2), ("security.findings", 2),
    ]
    text = runner.invoke(app, ["report", "--runs-dir", str(runs)]).output
    assert "review.findings #2 build/review attempt 2 (run 20260101T000000Z-aaaaaaaa): 0 findings" in text
    assert "security.findings #1 build/security-review attempt 1 (run 20260101T000000Z-aaaaaaaa): 1 findings" in text


def test_loop_state_after_the_last_round_of_each_node(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _task_0001_run(runs, "20260101T000000Z-aaaaaaaa")
    task = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)["tasks"][0]
    assert task["loop_decisions"] == [
        {"node": "build/review", "rounds": {"review.findings": 2}, "decision": "clean", "open_findings": 0},
        {"node": "build/security-review", "rounds": {"security.findings": 2}, "decision": "clean",
         "open_findings": 0},
    ]
    assert task["open_findings"] == 0
    text = runner.invoke(app, ["report", "--runs-dir", str(runs)]).output
    assert "loop ended" not in text and "on_findings" not in text
    assert "  loop state (0 open findings)" in text
    assert "    build/review after review.findings #2: clean (0 open findings)" in text


def test_node_without_reported_cost_is_unknown_and_apart_from_the_measured_total(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_id = "20260101T000000Z-aaaaaaaa"
    _routed_run(runs, run_id, tokens=100, cached=0)
    j = EventJournal(runs / run_id)
    j.append(NodeStartedEvent(node_id="build/commit-message", flow="build", step_id="commit-message",
                              module="commit-message", node_type="agent", task_id="T-1", account="agy",
                              harness="agy", model="gemini-4-neon-medium"))
    j.append(SessionBoundEvent(node_id="build/commit-message", task_id="T-1", session_id="s-agy"))
    j.append(NodeCompletedEvent(node_id="build/commit-message", task_id="T-1", tokens=50, duration_ms=100,
                                model="gemini-4-neon-medium"))
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    cost = data["tasks"][0]["cost_usd"]
    assert cost == {"nodes": {"build/implement": 0.5}, "total": 0.5, "estimated": {}, "estimated_total": 0, "unknown": ["build/commit-message"]}
    assert (data["cost_usd"], data["cost_unknown_nodes"]) == (0.5, 1)
    text = runner.invoke(app, ["report", "--runs-dir", str(runs)]).output
    assert "  cost $0.5000 (+1 nodes of unknown cost)" in text
    assert "    build/commit-message: unknown" in text
    assert "build/commit-message: $" not in text
    other = "20260102T000000Z-bbbbbbbb"
    _routed_run(runs, other, tokens=100, cached=0)
    total = json.loads(runner.invoke(app, ["report", run_id, other, "--runs-dir", str(runs), "--json"]).output)
    assert (total["total"]["cost_usd"], total["total"]["cost_unknown_nodes"]) == (1.0, 1)


def test_claude_nodes_report_no_unknown_cost(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _routed_run(runs, "20260101T000000Z-aaaaaaaa", tokens=100, cached=0)
    data = json.loads(runner.invoke(app, ["report", "--runs-dir", str(runs), "--json"]).output)
    assert data["tasks"][0]["cost_usd"] == {"nodes": {"build/implement": 0.5}, "total": 0.5, "estimated": {}, "estimated_total": 0, "unknown": []}
    assert data["cost_unknown_nodes"] == 0
    assert "unknown" not in runner.invoke(app, ["report", "--runs-dir", str(runs)]).output


def test_report_duration_of_a_resumed_run_sums_its_segments(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "r1"
    j = EventJournal(run_dir)
    j.append(RunStartedEvent(run_id="r1", workflow="wf", entry="build", only_task="T-1", ts="2026-01-01T10:00:00Z"))
    j.append(NodeStartedEvent(node_id="implement", flow="build", step_id="implement", module="implement",
                              node_type="agent", task_id="T-1", ts="2026-01-01T11:20:00Z"))
    # interrupted, resumed 5 minutes later; the old run_completed counts only the last segment
    j.append(RunStartedEvent(run_id="r1", workflow="wf", entry="build", only_task="T-1", resumed=True,
                             ts="2026-01-01T11:25:00Z"))
    j.append(NodeCompletedEvent(node_id="implement", task_id="T-1", duration_ms=100, ts="2026-01-01T11:26:00Z"))
    j.append(RunCompletedEvent(run_id="r1", ok=True, duration_ms=120_000, ts="2026-01-01T11:27:00Z"))

    from dopflow.report import build_report

    report = build_report(EventJournal(run_dir))
    assert report["duration_ms"] == 82 * 60_000
    assert report["wall_clock_ms"] == 87 * 60_000



def _two_tasks(runs: Path, *, stop: str) -> Path:
    """A unit run of two tasks: T-1 lands, then T-2 parks or fails (`stop`)."""
    run_dir = runs / "20260101-0000-aaaa"
    j = EventJournal(run_dir)
    j.append(RunStartedEvent(run_id=run_dir.name, workflow="wf", entry="build", only_task="U"))
    park = TaskPark(reason="which API?", kind="question")
    for task in ("T-1", "T-2"):
        j.append(NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", node_type="agent",
                                  task_id=task))
        if task == "T-1":
            criteria = [{"kind": "ac", "index": 1, "met": True}]
            j.append(NodeCompletedEvent(node_id="build/implement", task_id=task, outputs={"review.criteria": criteria}))
            j.append(PassEndedEvent(task_id=task, landed=True))
        elif stop == "park":
            j.append(NodeCompletedEvent(node_id="build/implement", task_id=task,
                                        outputs={"task.park": park.model_dump()}))
        else:
            j.append(NodeFailedEvent(node_id="build/implement", task_id=task, error="gate red"))
    j.append(RunCompletedEvent(run_id=run_dir.name, ok=False, park=park if stop == "park" else None,
                               error=None if stop == "park" else "gate red", landed_tasks=["T-1"]))
    return run_dir


@pytest.mark.parametrize(("stop", "outcome"), [("park", "parked"), ("fail", "failed")])
def test_each_task_reports_its_own_outcome(tmp_path: Path, stop: str, outcome: str) -> None:
    report = build_report(EventJournal(_two_tasks(tmp_path, stop=stop)))
    landed, stopped = report["tasks"]
    assert report["outcome"] == outcome
    assert (landed["outcome"], landed["error"], landed["park"]) == ("completed", None, None)
    assert landed["criteria_checked"] == ["ac #1"]
    assert stopped["outcome"] == outcome
    assert stopped["park"] == ({"reason": "which API?", "kind": "question"} if stop == "park" else None)
    assert stopped["error"] == (None if stop == "park" else "gate red")
    text = render_report(report)
    assert "Task T-1 · outcome completed" in text and f"Task T-2 · outcome {outcome}" in text
