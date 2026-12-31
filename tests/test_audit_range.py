"""`dop audit <a>..<b>`: the evidence of every commit in a git revision range."""

import json
import subprocess
from pathlib import Path

import pytest
from git_traps import Traps
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.journal import (
    ConfigChange,
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeSkippedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    PolicyChangedEvent,
    ResumeChangesAcceptedEvent,
    ResumeConfigChangedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SourceFile,
    TaskAsRead,
    WorkflowChangedEvent,
)

runner = CliRunner()
RUN = "20261210-1924-1462"
OTHER = "20261211-0800-beef"
META = {"references": ["REQ-7"], "note": "a`b\n# not a heading"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, subject: str, *trailers: str) -> str:
    args = [a for t in trailers for a in ("--trailer", t)]
    _git(repo, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m", subject, *args)
    return _git(repo, "rev-parse", "HEAD")


def _init(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    _commit(repo, "Start")
    _git(repo, "tag", "-a", "v1.1", "-m", "v1.1")
    return repo


def _record(runs: Path, run: str = RUN) -> None:
    j = EventJournal(runs / run)
    j.append(
        RunStartedEvent(
            run_id=run,
            workflow="wf",
            entry="build",
            task=TaskAsRead(id="T-1", title="t", meta=META),
            workflow_file=SourceFile(path="workflow.yaml", sha256="a" * 64, copy_path="artifacts/w"),
            policy_file=SourceFile(path="policy.yaml", sha256="b" * 64, copy_path="artifacts/p"),
            dopflow_version="0.9.1",
            dopflow_commit="c" * 40,
        )
    )

    def node(name: str, kind: str, attempt: int = 1) -> None:
        j.append(
            NodeStartedEvent(
                node_id=f"build/{name}", flow="build", step_id=name, module=name,
                node_type=kind, task_id="T-1", attempt=attempt,
            )
        )

    node("gate", "exec")
    j.append(NodeFailedEvent(node_id="build/gate", task_id="T-1", error="tests failed", exit_code=2, cmd="pytest"))
    node("gate", "exec", 2)
    j.append(NodeCompletedEvent(node_id="build/gate", task_id="T-1", exit_code=0, cmd="pytest"))
    node("review", "agent")
    j.append(
        NodeCompletedEvent(
            node_id="build/review",
            task_id="T-1",
            outputs={
                "review.findings": [
                    {"id": "F1", "severity": "high", "file": "f.py", "line": 3, "body": "bad\n\n## Fake \x1b[31m`x`"}
                ],
                "review.criteria": [{"kind": "ac", "index": 1, "met": True}],
            },
        )
    )
    j.append(NodeSkippedEvent(node_id="build/smoke", flow="build", step_id="smoke", module="smoke",
                              task_id="T-1", reason="no terminal"))
    changes = [ConfigChange(item="workflow", old="a" * 64, new="d" * 64)]
    j.append(WorkflowChangedEvent(path="workflow.yaml", parsed_sha256="a" * 64, file_sha256="e" * 64))
    j.append(PolicyChangedEvent(path="policy.yaml", parsed_sha256="b" * 64))
    j.append(ResumeConfigChangedEvent(run_id=run, changes=changes))
    j.append(ResumeChangesAcceptedEvent(run_id=run, changes=changes))
    j.append(RunCompletedEvent(run_id=run, ok=True, duration_ms=100))


def _audit(tmp_path: Path, rev: str, *extra: str):
    args = ["audit", "--repo", str(tmp_path / "repo"), "--runs-dir", str(tmp_path / "runs"), *extra, "--", rev]
    return runner.invoke(app, args)


def _history(tmp_path: Path) -> tuple[str, str, str]:
    """v1.1..v1.2: a commit of the run, a side commit no run made, and the merge of the two."""
    repo = _init(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side")
    lost = _commit(repo, "Lost `work` <b>\x1b[2J | # h")
    _git(repo, "checkout", "-q", "main")
    made = _commit(repo, "Made by the run", f"Dopflow: T-1 | {RUN}")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
    _git(repo, "tag", "v1.2")
    _record(tmp_path / "runs")
    return made, lost, _git(repo, "rev-parse", "HEAD")


def test_range_json_holds_one_object_per_commit_oldest_first(tmp_path: Path) -> None:
    made, lost, merge = _history(tmp_path)
    result = _audit(tmp_path, "v1.1..v1.2", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert sorted(d["commit"] for d in data) == sorted([made, lost, merge])
    assert data[-1]["commit"] == merge
    by_sha = {d["commit"]: d for d in data}
    found = by_sha[made]
    single = json.loads(_audit(tmp_path, made, "--json").output)
    assert found == {**single, "subject": "Made by the run"}
    assert found["events"][0]["task"]["meta"] == META
    assert by_sha[lost] == {"commit": lost, "subject": "Lost `work` <b>\x1b[2J | # h", "reason": by_sha[lost]["reason"]}
    assert "no Dopflow trailer" in by_sha[lost]["reason"]
    assert "no Dopflow trailer" in by_sha[merge]["reason"]


def test_range_markdown_gives_the_evidence_of_each_commit(tmp_path: Path) -> None:
    made, lost, merge = _history(tmp_path)
    result = _audit(tmp_path, "v1.1..v1.2")
    assert result.exit_code == 0, result.output
    text = result.output
    for sha in (made, lost, merge):
        assert sha in text
    assert "3 commits" in text and "2 without a run journal" in text
    sections = {s.split("`", 2)[1]: s for s in text.split("\n## ")[1:]}
    section = sections[made[:12]]
    for wanted in (
        RUN, "`T-1`", "REQ-7", "a" * 64, "b" * 64, "0.9.1", "c" * 12,
        "exit 2", "exit 0", "tests failed", "build/review", "high", "f.py:3", "`ac #1` met",
        "no terminal", "resumed with configuration changes", "accepted",
        # a line break in outside text reads as a space
        "`` bad ## Fake [31m`x` ``",
        "workflow file workflow.yaml is now eeeeeeeeeeee", "policy file policy.yaml is gone",
    ):
        assert wanted in section, wanted
    assert "No run journal" in sections[lost[:12]] and "no Dopflow trailer" in sections[lost[:12]]
    # outside text stays on its line, inside a code span, without control characters
    assert "\x1b" not in text
    assert not any(line.startswith(("# not", "## Fake")) for line in text.splitlines())
    assert "`` Lost `work` <b>[2J | # h ``" in text or "``Lost `work` <b>[2J | # h``" in text


def test_range_finds_commits_by_the_journal(tmp_path: Path) -> None:
    repo = _init(tmp_path)
    sha = _commit(repo, "No trailer")
    j = EventJournal(tmp_path / "runs" / OTHER)
    j.append(RunStartedEvent(run_id=OTHER, workflow="wf", entry="build"))
    j.append(NodeCompletedEvent(node_id="build/commit", task_id="T-9", head=sha))
    (data,) = json.loads(_audit(tmp_path, "v1.1..HEAD", "--json").output)
    assert (data["run_id"], data["task"], data["found_by"]) == (OTHER, "T-9", "journal")


def test_range_lists_a_commit_whose_journal_cannot_be_read(tmp_path: Path) -> None:
    repo = _init(tmp_path)
    _commit(repo, "Broken", f"Dopflow: T-1 | {RUN}")
    (tmp_path / "runs" / RUN).mkdir(parents=True)
    (tmp_path / "runs" / RUN / "events.jsonl").write_text('{"event": "from_the_future"}\n')
    result = _audit(tmp_path, "v1.1..HEAD", "--json")
    assert result.exit_code == 0, result.output
    (data,) = json.loads(result.output)
    assert "cannot be read" in data["reason"] and RUN in data["reason"]


@pytest.mark.parametrize("rev", ["v1.1..v1.1", "HEAD.."])
def test_empty_range_says_it_holds_no_commit(tmp_path: Path, rev: str) -> None:
    _init(tmp_path)
    result = _audit(tmp_path, rev)
    assert result.exit_code == 0, result.output
    assert "holds no commit" in result.output
    assert json.loads(_audit(tmp_path, rev, "--json").output) == []


@pytest.mark.parametrize(
    ("rev", "reason"),
    [
        ("v1.1...HEAD", "a...b"),
        ("v1.1..nope", "bad revision"),
        ("nope..HEAD", "bad revision"),
        ("--all..HEAD", "bad revision"),
        ("v1.1..--all", "bad revision"),
    ],
)
def test_range_refused(tmp_path: Path, rev: str, reason: str) -> None:
    _commit(_init(tmp_path), "More")
    result = _audit(tmp_path, rev)
    assert result.exit_code == 1, result.output
    assert reason in result.output


def test_a_single_revision_with_two_dots_is_no_range(tmp_path: Path) -> None:
    repo = _init(tmp_path)
    sha = _commit(repo, "fix a..b", f"Dopflow: T-1 | {RUN}")
    _record(tmp_path / "runs")
    data = json.loads(_audit(tmp_path, "HEAD^{/a..b}", "--json").output)
    assert data["commit"] == sha


def test_range_is_oldest_first_across_a_merged_side_branch(tmp_path: Path, monkeypatch) -> None:
    def at(day: int) -> None:
        for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(name, f"2026-01-{day:02}T12:00:00Z")

    at(1)
    repo = _init(tmp_path)
    at(2)
    _commit(repo, "day02")
    _git(repo, "checkout", "-q", "-b", "side", "v1.1")
    at(3)
    _commit(repo, "day03")
    _git(repo, "checkout", "-q", "main")
    at(4)
    _commit(repo, "day04")
    _git(repo, "checkout", "-q", "side")
    at(5)
    _commit(repo, "day05")
    _git(repo, "checkout", "-q", "main")
    at(6)
    _git(repo, "merge", "-q", "--no-ff", "-m", "day06", "side")
    data = json.loads(_audit(tmp_path, "v1.1..HEAD", "--json").output)
    assert [d["subject"] for d in data] == ["day02", "day03", "day04", "day05", "day06"]


def test_range_subjects_are_utf8_whatever_git_logs_in(tmp_path: Path) -> None:
    repo = _init(tmp_path)
    _commit(repo, "Gr\u00f6\u00dfe")
    _git(repo, "config", "i18n.logOutputEncoding", "ISO-8859-1")
    (data,) = json.loads(_audit(tmp_path, "v1.1..HEAD", "--json").output)
    assert data["subject"] == "Gr\u00f6\u00dfe"


@pytest.mark.parametrize("resumed", [False, True])
def test_range_markdown_lists_a_parked_gate_result(tmp_path: Path, resumed: bool) -> None:
    repo = _init(tmp_path)
    _commit(repo, "Parked", f"Dopflow: T-1 | {RUN}")
    j = EventJournal(tmp_path / "runs" / RUN)
    j.append(RunStartedEvent(run_id=RUN, workflow="wf", entry="build"))

    def start(attempt: int) -> None:
        j.append(
            NodeStartedEvent(
                node_id="build/gate", flow="build", step_id="gate", module="gate",
                node_type="exec", task_id="T-1", attempt=attempt,
            )
        )

    start(1)
    j.append(NodeWaitingEvent(node_id="build/gate", task_id="T-1", reason="docker is down", cmd="./gate", exit_code=75))
    if resumed:
        start(2)
        j.append(NodeCompletedEvent(node_id="build/gate", task_id="T-1", cmd="./gate", exit_code=0))
    text = _audit(tmp_path, "v1.1..HEAD").output
    assert "`build/gate` attempt 1 for `T-1`: parked, exit 75, cmd `./gate`, reason `docker is down`" in text
    assert ("`build/gate` attempt 2 for `T-1`: completed, exit 0" in text) is resumed


def test_range_lists_parents_before_children_whatever_their_dates(tmp_path: Path, monkeypatch) -> None:
    def at(day: int) -> None:
        for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(name, f"2026-01-{day:02}T12:00:00Z")

    at(1)
    repo = _init(tmp_path)
    at(10)
    _commit(repo, "p10")
    _git(repo, "branch", "side")
    at(3)
    _commit(repo, "child03")
    _git(repo, "checkout", "-q", "side")
    at(12)
    _commit(repo, "side12")
    _git(repo, "checkout", "-q", "main")
    at(13)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge13", "side")
    data = json.loads(_audit(tmp_path, "v1.1..HEAD", "--json").output)
    assert [d["subject"] for d in data] == ["p10", "child03", "side12", "merge13"]


def test_range_markdown_lists_each_configuration_a_run_started_with(tmp_path: Path) -> None:
    repo = _init(tmp_path)
    _commit(repo, "Restarted", f"Dopflow: T-1 | {RUN}")
    j = EventJournal(tmp_path / "runs" / RUN)
    for version in ("0.9.1", "0.9.1", "0.9.2"):
        j.append(RunStartedEvent(run_id=RUN, workflow="wf", entry="build", dopflow_version=version))
    text = _audit(tmp_path, "v1.1..HEAD").output
    configs = text.split("### Run configuration")[1].split("###")[0].strip().splitlines()
    assert [line.rsplit(" ", 1)[1] for line in configs] == ["`0.9.1`", "`0.9.2`"]


def test_range_markdown_says_a_task_no_run_started_with_is_not_journaled(tmp_path: Path) -> None:
    repo = _init(tmp_path)
    _commit(repo, "Package", f"Dopflow: T-1,T-2 | {RUN}")
    _record(tmp_path / "runs")
    text = _audit(tmp_path, "v1.1..HEAD").output
    assert "- Task meta of `T-1`: ``" in text
    assert "- Task meta of `T-2`: not journaled" in text


@pytest.mark.parametrize("rev", ["v1.1..HEAD", "HEAD"])
def test_audit_checks_no_signature(tmp_path: Path, rev: str) -> None:
    repo = _init(tmp_path)
    traps = Traps(tmp_path / "traps", repo)
    _record(tmp_path / "runs")
    # a commit node without a journaled HEAD: the report searches `git log` for the task's commit,
    # from the node's start on
    journal = EventJournal(tmp_path / "runs" / RUN)
    journal.append(
        NodeStartedEvent(node_id="build/commit", flow="build", step_id="commit", module="commit",
                         node_type="exec", task_id="T-1", attempt=1)
    )
    sha = traps.signed_commit(message=f"signed\n\nDopflow: T-1 | {RUN}")
    journal.append(NodeCompletedEvent(node_id="build/commit", task_id="T-1"))
    _git(repo, "reset", "-q", "--soft", sha)
    traps.signature_check()

    result = _audit(tmp_path, rev, "--json")

    assert result.exit_code == 0, result.output
    assert traps.ran() == []
    data = json.loads(result.output)
    (audit,) = data if isinstance(data, list) else [data]
    assert audit["report"]["tasks"][0]["commit"]["sha"] == sha  # the search read the signed commit


@pytest.mark.parametrize("rev", ["1" * 40, f"{'1' * 40}..HEAD"])
def test_audit_fetches_no_missing_commit(tmp_path: Path, rev: str) -> None:
    repo = _init(tmp_path)
    traps = Traps(tmp_path / "traps", repo)
    traps.promisor_remote()

    result = _audit(tmp_path, rev)

    assert result.exit_code == 1, result.output
    assert traps.ran() == []
