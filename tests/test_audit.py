"""`dop audit <rev>`: the run that made a commit, by its `Dopflow` trailer or by the journals."""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from dopflow.audit import _render_results
from dopflow.cli import app
from dopflow.journal import (
    EventJournal,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    TaskAsRead,
)

runner = CliRunner()
RUN = "20261210-1924-1462"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path, *trailers: str) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "f.txt").write_text("change\n")
    _git(repo, "add", "f.txt")
    args = [a for t in trailers for a in ("--trailer", t)]
    _git(repo, "commit", "-q", "-m", "Change f", *args)
    return repo, _git(repo, "rev-parse", "HEAD")


def _record(runs: Path, *, head: str | None = None, run: str = RUN) -> None:
    j = EventJournal(runs / run)
    j.append(RunStartedEvent(run_id=run, workflow="wf", entry="build"))
    for task in ("T-1", "T-2"):
        j.append(NodeStartedEvent(node_id="build/commit", flow="build", step_id="commit", module="commit",
                                  node_type="exec", task_id=task, attempt=1))
        j.append(NodeCompletedEvent(node_id="build/commit", task_id=task, duration_ms=10,
                                    head=head if task == "T-1" else None))
    j.append(RunCompletedEvent(run_id=run, ok=True, duration_ms=100))


def _audit(repo: Path, runs: Path, *extra: str):
    return runner.invoke(app, ["audit", "HEAD", "--repo", str(repo), "--runs-dir", str(runs), *extra])


def test_audit_finds_the_run_by_trailer_and_narrows_to_its_task(tmp_path: Path) -> None:
    repo, sha = _repo(tmp_path, f"Dopflow: T-1 | {RUN} | 🤖 Reviewed-by: a joke | with a bar")
    runs = tmp_path / "runs"
    _record(runs)
    result = _audit(repo, runs, "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert (data["commit"], data["run_id"], data["task"], data["found_by"]) == (sha, RUN, "T-1", "trailer")
    assert [t["task"] for t in data["report"]["tasks"]] == ["T-1"]
    assert {e.get("task_id") for e in data["events"]} == {None, "T-1"}
    text = _audit(repo, runs).output
    assert f"run {RUN} · task T-1 (by trailer lookup)" in text
    assert "Journal:" in text and "build/commit" in text


def test_audit_of_a_trailer_without_task_reads_the_whole_run(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, f"Dopflow: | {RUN}")
    runs = tmp_path / "runs"
    _record(runs)
    data = json.loads(_audit(repo, runs, "--json").output)
    assert (data["run_id"], data["task"], data["found_by"]) == (RUN, None, "trailer")
    assert {e.get("task_id") for e in data["events"]} == {None, "T-1", "T-2"}


def test_audit_reads_no_separate_task_and_run_trailers(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, "Task:T-1", f"Dopflow-Run:{RUN}")
    runs = tmp_path / "runs"
    _record(runs)
    result = _audit(repo, runs)
    assert result.exit_code == 1
    assert "no Dopflow trailer" in result.output


def test_audit_without_run_trailer_finds_the_run_that_journaled_the_commit(tmp_path: Path) -> None:
    repo, sha = _repo(tmp_path)
    runs = tmp_path / "runs"
    _record(runs, head=sha)
    _record(runs, head=sha, run="20261210-2000-abcd")  # a later run that journals the same HEAD
    data = json.loads(_audit(repo, runs, "--json").output)
    assert (data["run_id"], data["task"], data["found_by"]) == (RUN, "T-1", "journal")


def test_audit_says_the_run_is_not_on_this_machine(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, f"Dopflow: T-1 | {RUN}")
    result = _audit(repo, tmp_path / "runs")
    assert result.exit_code == 1
    assert f"names run {RUN}" in result.output and "machine that ran them" in result.output


def test_audit_of_a_commit_no_run_made(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    result = _audit(repo, tmp_path / "runs")
    assert result.exit_code == 1
    assert "no Dopflow trailer" in result.output


def test_audit_of_an_unknown_revision(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    result = runner.invoke(app, ["audit", "nope", "--repo", str(repo), "--runs-dir", str(tmp_path / "runs")])
    assert result.exit_code == 1
    assert "git cannot read commit nope" in result.output


def test_audit_refuses_a_run_trailer_that_is_no_run_id(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    outside = tmp_path / "elsewhere"
    _record(outside, run=RUN)  # a journal outside the runs directory that the trailer points at
    repo, _ = _repo(tmp_path, f"Dopflow: T-1 | ../elsewhere/{RUN}")
    result = _audit(repo, runs)
    assert result.exit_code == 1
    assert "no run id" in result.output


def test_audit_shows_head_dirty_command_and_exit_code_per_attempt(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, f"Dopflow: T-1 | {RUN}")
    runs = tmp_path / "runs"
    j = EventJournal(runs / RUN)
    j.append(RunStartedEvent(run_id=RUN, workflow="wf", entry="build", only_task="T-1"))
    j.append(
        NodeStartedEvent(
            node_id="build/implement",
            flow="build",
            step_id="implement",
            module="implement",
            node_type="agent",
            task_id="T-1",
            attempt=1,
            head="a" * 40,
            dirty=False,
        )
    )
    j.append(NodeCompletedEvent(node_id="build/implement", task_id="T-1", duration_ms=100))
    j.append(
        NodeStartedEvent(
            node_id="build/gate",
            flow="build",
            step_id="gate",
            module="gate",
            node_type="exec",
            task_id="T-1",
            attempt=1,
            head="b" * 40,
            dirty=True,
        )
    )
    j.append(
        NodeCompletedEvent(
            node_id="build/gate",
            task_id="T-1",
            duration_ms=50,
            cmd="uv run pytest -q",
            exit_code=0,
        )
    )
    j.append(RunCompletedEvent(run_id=RUN, ok=True, duration_ms=200))

    res_json = _audit(repo, runs, "--json")
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    attempts = data["report"]["tasks"][0]["duration_ms"]["attempts"]
    assert attempts[0]["head"] == "a" * 40
    assert attempts[0]["dirty"] is False
    assert attempts[0]["cmd"] is None
    assert attempts[0]["exit_code"] is None
    assert attempts[1]["head"] == "b" * 40
    assert attempts[1]["dirty"] is True
    assert attempts[1]["cmd"] == "uv run pytest -q"
    assert attempts[1]["exit_code"] == 0

    text = _audit(repo, runs).output
    report_part, journal_part = text.split("Journal:\n", 1)
    for section in (report_part, journal_part):
        assert f"head {'a' * 12} (clean)" in section
        assert f"head {'b' * 12} (dirty)" in section
        assert "exit 0" in section
        assert "cmd uv run pytest -q" in section



def test_audit_shows_the_meta_run_started_journaled_as_it_is(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, f"Dopflow: T-1 | {RUN}")
    runs = tmp_path / "runs"
    meta = {"references": ["REQ-7"], "anything": {"plan": "one\ntwo"}}
    j = EventJournal(runs / RUN)
    j.append(RunStartedEvent(run_id=RUN, workflow="wf", entry="build", task=TaskAsRead(id="T-1", title="t", meta=meta)))

    data = json.loads(_audit(repo, runs, "--json").output)
    assert data["events"][0]["task"]["meta"] == meta
    journal_part = _audit(repo, runs).output.split("Journal:\n", 1)[1]
    (line,) = [ln for ln in journal_part.splitlines() if "meta of T-1:" in ln]
    assert json.loads(line.split("meta of T-1:", 1)[1]) == meta


def _attempt_journal(runs: Path, *, ok: bool) -> None:
    j = EventJournal(runs / RUN)
    j.append(RunStartedEvent(run_id=RUN, workflow="wf", entry="build"))
    j.append(NodeStartedEvent(node_id="build/review", flow="build", step_id="review", module="review",
                              node_type="agent", task_id="T-1", attempt=1))
    outs = {"review.summary": "FULL TEXT", "review.findings": [{"severity": "high", "body": "x"}]}
    if ok:
        j.append(NodeCompletedEvent(node_id="build/review", task_id="T-1", duration_ms=1, outputs=outs))
    else:
        from dopflow.journal import NodeFailedEvent
        j.append(NodeFailedEvent(node_id="build/review", task_id="T-1", error="boom", outputs=outs))
    j.append(RunCompletedEvent(run_id=RUN, ok=ok, duration_ms=100))


def test_audit_prints_an_attempts_full_outputs_without_a_commit(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _attempt_journal(runs, ok=False)
    result = runner.invoke(app, ["audit", f"{RUN}/T-1/review#1", "--runs-dir", str(runs)])
    assert result.exit_code == 0, result.output
    assert "FULL TEXT" in result.output and "boom" in result.output and '"severity": "high"' in result.output
    data = json.loads(runner.invoke(app, ["audit", f"{RUN}/T-1/review#1", "--runs-dir", str(runs), "--json"]).output)
    assert data["outputs"]["review.summary"] == "FULL TEXT"


def test_audit_of_an_attempt_answers_after_the_worktree_is_removed(tmp_path: Path, monkeypatch) -> None:
    import shutil

    work = tmp_path / "worktree"
    work.mkdir()
    runs = tmp_path / "journals"  # outside the worktree
    _attempt_journal(runs, ok=True)
    shutil.rmtree(work)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["audit", f"{RUN}/T-1/review#1", "--runs-dir", str(runs)])
    assert result.exit_code == 0 and "FULL TEXT" in result.output


def test_audit_of_an_unknown_attempt_exits_1(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _attempt_journal(runs, ok=True)
    result = runner.invoke(app, ["audit", f"{RUN}/T-1/review#7", "--runs-dir", str(runs)])
    assert result.exit_code == 1


def test_audit_names_the_attempt_of_each_loop_end() -> None:
    ends = [
        LoopEndedEvent(
            node_id="build/review", task_id="T-1", flow="build", step_id="review", attempt=n,
            reason="max", outcome="pass",
        )
        for n in (3, 4, 3)
    ]

    lines = _render_results(list(ends))

    assert [line.split(" for ")[0] for line in lines] == [
        "- `build/review` attempt 3",
        "- `build/review` attempt 4",
        "- `build/review` attempt 3",
    ]
