"""The pr-live notifier against a fake forge command (no real forge call is ever made)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from dopflow.notifiers import notify_all
from dopflow.plugin import RoundEnded, RoundStarted, UnitEnded, VerifyResults
from dopflow_pr_live import BEGIN_MARKER, END_MARKER, PrLiveNotifier, merge_section
from dopflow_pr_live.notifier import LivePrUnavailable

ROUND = "20261219-1000-abcd"
HEADER = "# Wave\n\nhand-written intro\n\n"
FOOTER = "\n\n## Merge danger\nnone\n"
OPENING = f"{HEADER}{BEGIN_MARKER}\nplanned\n{END_MARKER}{FOOTER}"


class Forge:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dir = tmp / "forge"
        self.dir.mkdir()
        monkeypatch.setenv("FAKE_FORGE_DIR", str(self.dir))
        self.cmd = f"{sys.executable} {Path(__file__).parent / 'fake_forge.py'}"

    def open_pr(self, body: str, *, draft: bool = True) -> None:
        pr = {"body": body, "isDraft": draft, "labels": [], "comments": []}
        (self.dir / "pr.json").write_text(json.dumps(pr), encoding="utf-8")

    def fail(self, sub: str = "", *, code: int = 1, stderr: str = "forge exploded\n") -> None:
        (self.dir / "fail").write_text(json.dumps({"sub": sub, "code": code, "stderr": stderr}), encoding="utf-8")

    @property
    def pr(self) -> dict:
        return json.loads((self.dir / "pr.json").read_text(encoding="utf-8"))

    def calls(self, sub: str | None = None) -> list[list[str]]:
        log = self.dir / "calls.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [r for r in rows if sub is None or r[:2] == ["pr", sub]]


@pytest.fixture
def forge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Forge:
    return Forge(tmp_path, monkeypatch)


def make(forge: Forge, tmp_path: Path) -> PrLiveNotifier:
    return PrLiveNotifier(forge_cmd=forge.cmd, runs_dir=tmp_path / "runs", cwd=tmp_path)


def unit(unit_id: str, status: str = "ok", *, landed: bool = True, error: str | None = None, rounds: int = 2) -> UnitEnded:
    report = {"tasks": [{"task": unit_id, "review_rounds": [{}] * rounds}]}
    return UnitEnded(round_id=ROUND, unit_id=unit_id, run_id=f"run-{unit_id}", status=status, landed=landed, error=error, report=report)


def test_merge_replaces_only_the_marked_text() -> None:
    merged = merge_section(OPENING, "live")
    assert merged == f"{HEADER}{BEGIN_MARKER}\nlive\n{END_MARKER}{FOOTER}"
    assert merge_section(merged, "live") == merged


def test_merge_appends_when_markers_are_missing_or_broken() -> None:
    assert merge_section("text\n", "x") == f"text\n\n{BEGIN_MARKER}\nx\n{END_MARKER}\n"
    assert merge_section("text", "x") == f"text\n\n{BEGIN_MARKER}\nx\n{END_MARKER}\n"
    assert merge_section("", "x") == f"{BEGIN_MARKER}\nx\n{END_MARKER}\n"
    broken = f"a {END_MARKER} b {BEGIN_MARKER} c"
    assert merge_section(broken, "x").startswith(broken)


def test_section_follows_the_round(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING)
    n = make(forge, tmp_path)
    n.notify(RoundStarted(round_id=ROUND, units=["u1", "u2"]))
    body = forge.pr["body"]
    assert body.startswith(HEADER) and body.endswith(FOOTER)
    assert f"`{ROUND}`" in body and str(tmp_path / "runs" / ROUND) in body
    n.notify(unit("u1"))
    n.notify(unit("u2", "parked", landed=False, error="needs a decision"))
    n.notify(VerifyResults(round_id=ROUND, unit_id="u1", run_id="run-u1", ok=True, criteria=[{"met": True}]))
    body = forge.pr["body"]
    assert "| u1 | landed | 2 | — |" in body
    assert "| u2 | parked | 2 | needs a decision |" in body
    assert "green for `u1` (1/1 criteria met" in body
    assert body.startswith(HEADER) and body.endswith(FOOTER)
    assert forge.pr["isDraft"] and not forge.pr["labels"] and not forge.pr["comments"]


def test_no_edit_when_the_section_is_unchanged(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING)
    n = make(forge, tmp_path)
    n.notify(RoundStarted(round_id=ROUND, units=["u1"]))
    n.notify(RoundStarted(round_id=ROUND, units=["u1"]))
    assert len(forge.calls("edit")) == 1


def test_resume_updates_the_same_pr_and_keeps_earlier_units(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING)
    make(forge, tmp_path).notify(unit("u1"))
    fresh = make(forge, tmp_path)  # a new process continues the round
    fresh.notify(RoundStarted(round_id=ROUND, units=["u1", "u2"]))
    assert "| u1 | landed |" in forge.pr["body"] and "| u2 | pending |" in forge.pr["body"]
    assert not forge.calls("create")
    assert all(call[2] == "wave/" + ROUND for call in forge.calls("view"))


def test_red_unit_verify_updates_the_section_only(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING, draft=False)
    n = make(forge, tmp_path)
    n.notify(VerifyResults(round_id=ROUND, unit_id="u1", run_id="run-u1", ok=False, open_findings=[{"body": "x"}]))
    pr = forge.pr
    assert "red for `u1`" in pr["body"]
    assert pr["isDraft"] is False and pr["labels"] == [] and pr["comments"] == []
    n.notify(RoundEnded(round_id=ROUND, ok=True, landed=True))
    pr = forge.pr
    assert pr["isDraft"] is False and pr["labels"] == [] and pr["comments"] == []
    assert not forge.calls("ready")


def test_aborted_round_undoes_ready_and_comments_once(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING, draft=False)
    n = make(forge, tmp_path)
    end = RoundEnded(round_id=ROUND, ok=False, error="aborted")
    n.notify(end)
    n.notify(end)
    pr = forge.pr
    assert pr["isDraft"] is True and pr["labels"] == ["wave:red"] and len(pr["comments"]) == 1
    assert str(tmp_path / "runs" / ROUND) in pr["comments"][0]
    assert len(forge.calls("ready")) == 1


def test_aborted_round_is_red_and_a_later_green_end_clears_the_label(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING)
    n = make(forge, tmp_path)
    n.notify(RoundEnded(round_id=ROUND, ok=False, error="aborted by operator"))
    assert forge.pr["labels"] == ["wave:red"] and "aborted by operator" in forge.pr["comments"][0]
    assert "Red:" in forge.pr["body"]
    n.notify(RoundEnded(round_id=ROUND, ok=True, landed=True))
    assert forge.pr["labels"] == [] and "Red:" not in forge.pr["body"]
    assert forge.pr["isDraft"] is True  # marking ready stays the workflow's job


def test_custom_label_and_branch(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING)
    n = PrLiveNotifier(
        forge_cmd=forge.cmd, runs_dir=tmp_path / "runs", cwd=tmp_path, label="needs-work", branch_template="w/{round_id}"
    )
    n.notify(RoundEnded(round_id=ROUND, ok=False, error="x"))
    assert forge.pr["labels"] == ["needs-work"]
    assert forge.calls("view")[0][2] == f"w/{ROUND}"


def test_options_read_from_the_environment(forge: Forge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOP_FORGE_CMD", forge.cmd)
    monkeypatch.setenv("DOP_LIVE_PR_LABEL", "stop")
    monkeypatch.setenv("DOP_LIVE_PR_BRANCH", "x-{round_id}")
    forge.open_pr(OPENING)
    PrLiveNotifier(runs_dir=tmp_path / "runs", cwd=tmp_path).notify(RoundEnded(round_id=ROUND, ok=False))
    assert forge.pr["labels"] == ["stop"] and forge.calls("view")[0][2] == f"x-{ROUND}"


def test_without_a_pr_every_event_is_skipped_without_a_failure(forge: Forge, tmp_path: Path) -> None:
    n = make(forge, tmp_path)
    failures: list[tuple[str, str, str]] = []
    for event in (
        RoundStarted(round_id=ROUND, units=["u1"]),
        unit("u1"),
        VerifyResults(round_id=ROUND, unit_id="u1", run_id="run-u1", ok=True, criteria=[{"met": True}]),
        RoundEnded(round_id=ROUND, ok=False, error="x"),
    ):
        notify_all([n], event, on_failure=lambda *a: failures.append(a))
    assert failures == []
    assert [c[1] for c in forge.calls()] == ["view"] * 4


def test_state_collected_before_the_pr_shows_at_the_next_event(forge: Forge, tmp_path: Path) -> None:
    make(forge, tmp_path).notify(unit("u1"))
    forge.open_pr(OPENING)
    make(forge, tmp_path).notify(RoundEnded(round_id=ROUND, ok=True, landed=True))
    body = forge.pr["body"]
    assert "| u1 | landed | 2 | — |" in body and "ended ok, landed" in body
    assert body.startswith(HEADER) and body.endswith(FOOTER)


NO_PR = f'no pull requests found for branch "wave/{ROUND}"'


@pytest.mark.parametrize(
    ("code", "stderr"),
    [
        (1, "forge exploded\n"),
        (4, "To get started with GitHub CLI, please run:  gh auth login\n"),
        (1, "error connecting to api.github.com\n"),
        (1, "HTTP 401: Bad credentials (https://api.github.com/graphql)\n"),
        (2, f"{NO_PR}\n"),
        (1, f"{NO_PR}\nHTTP 502: Bad Gateway\n"),
        (1, f"HTTP 502: Bad Gateway\n{NO_PR}\n"),
        (1, 'no pull requests found for branch "another"\n'),
        (1, ""),
    ],
)
def test_any_other_view_failure_is_reported(forge: Forge, tmp_path: Path, code: int, stderr: str) -> None:
    forge.fail("view", code=code, stderr=stderr)
    failures: list[tuple[str, str, str]] = []
    notify_all([make(forge, tmp_path)], unit("u1"), on_failure=lambda *a: failures.append(a))
    assert failures and failures[0][0] == "pr-live" and f"pr view failed ({code})" in failures[0][2]


@pytest.mark.parametrize("stderr", ["forge exploded\n", f"{NO_PR}\n"])
def test_a_failing_edit_of_an_existing_pr_is_reported(forge: Forge, tmp_path: Path, stderr: str) -> None:
    forge.open_pr(OPENING)
    forge.fail("edit", stderr=stderr)
    failures: list[tuple[str, str, str]] = []
    notify_all([make(forge, tmp_path)], unit("u1"), on_failure=lambda *a: failures.append(a))
    assert failures and "pr edit failed (1)" in failures[0][2]
    assert forge.pr["body"] == OPENING


def test_forge_failure_never_propagates_through_the_engine_hook(forge: Forge, tmp_path: Path) -> None:
    forge.open_pr(OPENING)
    forge.fail()
    failures: list[tuple[str, str, str]] = []
    notify_all([make(forge, tmp_path)], unit("u1"), on_failure=lambda *a: failures.append(a))
    assert failures and "forge exploded" in failures[0][2]
    assert forge.pr["body"] == OPENING


def test_a_missing_forge_binary_is_reported(tmp_path: Path) -> None:
    n = PrLiveNotifier(forge_cmd="/nonexistent/forge", runs_dir=tmp_path / "runs", cwd=tmp_path)
    with pytest.raises(LivePrUnavailable):
        n.notify(RoundStarted(round_id=ROUND, units=["u"]))


def test_registered_as_a_notifier_entry_point() -> None:
    from dopflow.notifiers import available_notifiers, load_notifier

    assert "pr-live" in available_notifiers()
    assert load_notifier("pr-live").name == "pr-live"
