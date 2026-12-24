"""The PR landing recipe: collect, classify, fetch, close and example workflow validation, offline."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from dopflow.protocols import Task
from dopflow.schema import load_workflow
from dopflow.testing import FakeTaskProvider
from dopflow.validation import validate_workflow

ROOT = Path(__file__).resolve().parent.parent


def _module() -> ModuleType:
    path = ROOT / "examples" / "recipes" / "pr_land.py"
    spec = importlib.util.spec_from_file_location("pr_land", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pr_land"] = mod
    spec.loader.exec_module(mod)
    return mod


def _proc(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_example_workflow_validates_without_errors_or_warnings() -> None:
    path = ROOT / "examples" / "recipes" / "pr_land.yaml"
    wf = load_workflow(path)
    report = validate_workflow(wf, workflow_dir=path.parent)
    assert report.errors == []
    assert report.warnings == []


def test_classify_detects_pr_label_and_defaults_to_build() -> None:
    mod = _module()
    assert mod.classify_labels(json.dumps(["backend", "pr:42"])) == {
        "classify.mode": "land-pr",
        "pr.number": "42",
    }
    assert mod.classify_labels("PR:7,docs") == {"classify.mode": "land-pr", "pr.number": "7"}
    assert mod.classify_labels(json.dumps(["backend", "security"])) == {
        "classify.mode": "build",
        "pr.number": "",
    }
    assert mod.classify_labels("") == {"classify.mode": "build", "pr.number": ""}


def test_collect_matches_existing_tasks_and_creates_missing_ones() -> None:
    mod = _module()
    existing_by_label = Task(id="TASK-0001", title="Fix parser", status="in_progress", labels=["pr:12"])
    existing_by_mention = Task(id="TASK-0002", title="Add cache", status="in_progress", labels=[])
    provider = FakeTaskProvider([existing_by_label, existing_by_mention])

    prs = [
        mod.PullRequest(
            number=12,
            title="Fix parser edge case",
            body="Fixes edge case",
            url="https://example.test/pr/12",
            base_ref="main",
            head_ref="fix/parser",
            head_sha="aaa111",
            is_draft=False,
        ),
        mod.PullRequest(
            number=15,
            title="TASK-0002: Add cache layer",
            body="Implements caching",
            url="https://example.test/pr/15",
            base_ref="main",
            head_ref="feat/cache",
            head_sha="bbb222",
            is_draft=False,
        ),
        mod.PullRequest(
            number=19,
            title="Add metrics endpoint",
            body="Summary.\n\n- [ ] Exports `/metrics`\n- [x] Unit tests pass\n",
            url="https://example.test/pr/19",
            base_ref="main",
            head_ref="feat/metrics",
            head_sha="ccc333",
            is_draft=False,
            author="bot-small",
        ),
    ]

    tasks = provider.list_tasks()
    candidates = [mod.Candidate(pr=pr, task=mod.match_task_for_pr(pr, tasks)) for pr in prs]
    assert candidates[0].task is not None and candidates[0].task.id == "TASK-0001"
    assert candidates[1].task is not None and candidates[1].task.id == "TASK-0002"
    assert candidates[2].task is None

    result = mod.apply_selection(candidates, provider)
    assert [t.id for _, t in result.updated] == ["TASK-0001", "TASK-0002"]
    assert all(t.status == "ready" for _, t in result.updated)
    assert "pr:15" in provider.get_task("TASK-0002").labels

    assert len(result.created) == 1
    created_pr, created_task = result.created[0]
    assert created_pr.number == 19
    assert created_task.status == "ready"
    assert "pr:19" in created_task.labels
    assert "untrusted" in created_task.labels  # its text comes from the pull request
    assert "untrusted" not in provider.get_task("TASK-0002").labels  # a board task keeps its own text
    assert [c.text for c in created_task.criteria] == ["Exports `/metrics`", "Unit tests pass"]


def test_collect_gives_a_task_without_a_tier_the_collect_tier() -> None:
    mod = _module()
    tiered = Task(id="TASK-0001", title="Fix parser", status="todo", labels=["pr:12"], tier="reasoning")
    untiered = Task(id="TASK-0002", title="Add cache", status="todo", labels=["pr:15"])
    provider = FakeTaskProvider([tiered, untiered])
    prs = [
        mod.PullRequest(number=n, title=f"PR {n}", body="", url="", base_ref="main", head_ref="x", head_sha="s", is_draft=False)
        for n in (12, 15, 19)
    ]
    tasks = provider.list_tasks()
    candidates = [mod.Candidate(pr=pr, task=mod.match_task_for_pr(pr, tasks)) for pr in prs]
    result = mod.apply_selection(candidates, provider, tier="standard")
    assert "tier:standard" not in provider.get_task("TASK-0001").labels
    assert "tier:standard" in provider.get_task("TASK-0002").labels
    assert mod.build_task_spec(prs[2], tier="standard").tier == "standard"
    assert len(result.created) == 1


def test_fetch_parks_on_draft_closed_or_base_mismatch(tmp_path: Path) -> None:
    mod = _module()

    def run_view(payload: dict[str, Any]) -> Any:
        def _runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            return _proc(stdout=json.dumps(payload))

        return _runner

    base_payload = {
        "number": 42,
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "release/1.0",
        "headRefName": "feat/x",
        "headRefOid": "deadbeef1234",
        "title": "Feat X",
        "url": "https://example.test/pr/42",
        "body": "",
    }
    rc, outputs, msg = mod.fetch_pr(pr_number=42, base="main", remote="origin", cwd=tmp_path, runner=run_view(base_payload))
    assert rc == 75
    assert outputs is None
    assert "release/1.0" in msg

    draft_payload = {**base_payload, "baseRefName": "main", "isDraft": True}
    rc, outputs, msg = mod.fetch_pr(pr_number=42, base="main", remote="origin", cwd=tmp_path, runner=run_view(draft_payload))
    assert rc == 75
    assert "draft" in msg.lower()

    closed_payload = {**base_payload, "baseRefName": "main", "state": "CLOSED"}
    rc, outputs, msg = mod.fetch_pr(pr_number=42, base="main", remote="origin", cwd=tmp_path, runner=run_view(closed_payload))
    assert rc == 75
    assert "CLOSED" in msg


def test_fetch_merges_and_emits_pinned_outputs(tmp_path: Path) -> None:
    mod = _module()
    calls: list[list[str]] = []
    payload = {
        "number": 42,
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat/x",
        "headRefOid": "deadbeef1234",
        "title": "Feat X",
        "url": "https://example.test/pr/42",
        "body": "",
    }

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[0] == "gh":
            return _proc(stdout=json.dumps(payload))
        if argv[:2] == ["git", "rev-parse"]:
            return _proc(stdout="deadbeef1234\n")
        return _proc()

    rc, outputs, msg = mod.fetch_pr(pr_number=42, base="main", remote="origin", cwd=tmp_path, runner=runner)
    assert rc == 0
    assert msg == ""
    assert outputs == {
        "pr.number": "42",
        "pr.head_sha": "deadbeef1234",
        "pr.base_ref": "main",
        "pr.url": "https://example.test/pr/42",
        "pr.title": "Feat X",
    }
    assert calls[1] == ["git", "fetch", "origin", "pull/42/head"]
    assert calls[2] == ["git", "rev-parse", "FETCH_HEAD"]
    assert calls[3][:4] == ["git", "merge", "--no-ff", "--no-edit"]


def _open_pr_runner(
    calls: list[list[str]], *, fetched: str = "deadbeef1234", squash_rc: int = 0
) -> Any:
    payload = {
        "number": 42,
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": "feat/x",
        "headRefOid": "deadbeef1234",
        "title": "Feat X",
        "url": "https://example.test/pr/42",
        "body": "",
    }

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[0] == "gh":
            return _proc(stdout=json.dumps(payload))
        if argv[:2] == ["git", "rev-parse"]:
            return _proc(stdout=fetched + "\n")
        if argv[:3] == ["git", "merge", "--squash"]:
            return _proc(stderr="CONFLICT (content)", rc=squash_rc)
        return _proc()

    return runner


def test_fetch_parks_when_the_head_moved_between_check_and_fetch(tmp_path: Path) -> None:
    mod = _module()
    calls: list[list[str]] = []
    runner = _open_pr_runner(calls, fetched="cafecafe9999")
    rc, outputs, msg = mod.fetch_pr(pr_number=42, base="main", remote="origin", cwd=tmp_path, runner=runner)
    assert (rc, outputs) == (75, None)
    assert "moved" in msg
    assert not any(c[:2] == ["git", "merge"] for c in calls)


def test_fetch_squash_stages_the_change_and_parks_on_a_conflict(tmp_path: Path) -> None:
    mod = _module()
    calls: list[list[str]] = []
    rc, outputs, _ = mod.fetch_pr(
        pr_number=42, base="main", remote="origin", cwd=tmp_path, squash=True, runner=_open_pr_runner(calls)
    )
    assert rc == 0
    assert outputs["pr.head_sha"] == "deadbeef1234"
    assert calls[-1] == ["git", "merge", "--squash", "FETCH_HEAD"]

    calls.clear()
    rc, outputs, msg = mod.fetch_pr(
        pr_number=42,
        base="main",
        remote="origin",
        cwd=tmp_path,
        squash=True,
        runner=_open_pr_runner(calls, squash_rc=1),
    )
    assert (rc, outputs) == (75, None)
    assert "rebase it onto main" in msg
    assert calls[-1] == ["git", "reset", "-q", "--merge"]


def test_close_wave_closes_the_pull_requests_its_landed_unit_runs_fetched(tmp_path: Path) -> None:
    from dopflow.journal import EventJournal, NodeCompletedEvent, UnitRunEndedEvent

    mod = _module()
    runs = tmp_path / "runs"
    wave = EventJournal(runs / "wave-1")
    for unit, run_id, landed in (("TASK-1", "run-1", True), ("TASK-2", "run-2", False), ("TASK-3", "run-3", True)):
        wave.append(UnitRunEndedEvent(node_id="wave/lanes", unit=unit, run_id=run_id, landed=landed, status="ok"))
    for run_id, outputs in (
        ("run-1", {"pr.number": "42", "pr.head_sha": "aaa111"}),
        ("run-2", {"pr.number": "43", "pr.head_sha": "bbb222"}),
        ("run-3", {"pr.number": "", "classify.mode": "build"}),
    ):
        EventJournal(runs / run_id).append(NodeCompletedEvent(node_id="pr-land/fetch-pr", outputs=outputs))
    assert mod.landed_pull_requests(runs, "wave-1") == [(42, "aaa111", "run-1")]

    calls: list[list[str]] = []

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "view"] and argv[3] == "wave/wave-1":
            return _proc(stdout=json.dumps({"url": "https://example.test/pr/50"}))
        if argv[:3] == ["gh", "pr", "view"]:
            return _proc(
                stdout=json.dumps(
                    {"state": "OPEN", "headRefOid": "aaa111", "headRefName": "feat/x", "isCrossRepository": False}
                )
            )
        return _proc()

    rc = mod.main(
        ["close", "--wave", "wave-1", "--runs-dir", str(runs), "--reference-branch", "wave/wave-1", "--delete-branch"],
        runner=runner,
    )
    assert rc == 0
    close = next(c for c in calls if c[:3] == ["gh", "pr", "close"])
    assert close[3] == "42"
    assert "https://example.test/pr/50" in close[close.index("--comment") + 1]
    assert "--delete-branch" not in close  # gh would delete a local branch too
    assert calls[-1] == ["git", "push", "-q", "origin", "--delete", "feat/x"]


def test_close_refuses_when_remote_head_moved_and_closes_when_matching(tmp_path: Path) -> None:
    mod = _module()

    def moved_runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return _proc(stdout=json.dumps({"state": "OPEN", "headRefOid": "newsha999999"}))

    rc, msg = mod.close_pr(
        pr_number=42,
        head_sha="oldsha111111",
        wave_id="wave-1",
        commit="abc123456789",
        cwd=tmp_path,
        runner=moved_runner,
    )
    assert rc == 75
    assert "moved" in msg

    calls: list[list[str]] = []

    def ok_runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if "view" in argv:
            return _proc(stdout=json.dumps({"state": "OPEN", "headRefOid": "oldsha111111"}))
        return _proc()

    rc, msg = mod.close_pr(
        pr_number=42,
        head_sha="oldsha111111",
        wave_id="wave-1",
        commit="abc123456789",
        cwd=tmp_path,
        runner=ok_runner,
    )
    assert rc == 0
    assert calls[1][:4] == ["gh", "pr", "close", "42"]


def test_preview_panel_wraps_metadata_and_description() -> None:
    mod = _module()
    pr = mod.PullRequest(
        number=3,
        title="Add findings collector",
        body="First paragraph with enough words to wrap across multiple narrow terminal lines.\n\n- [ ] Check one",
        url="https://example.test/pr/3",
        base_ref="main",
        head_ref="feat/findings",
        head_sha="abc123",
        is_draft=False,
        author="bob",
    )
    lines = mod._wrap_preview_lines(pr, width=40)
    assert lines[0].startswith("#3  feat/findings -> main  @bob")
    assert "" in lines
    assert any("Check one" in line for line in lines)
    assert all(len(line) <= 38 for line in lines[2:])

    empty = mod.PullRequest(
        number=4,
        title="Empty body",
        body="",
        url="",
        base_ref="main",
        head_ref="fix/empty",
        head_sha="def456",
        is_draft=False,
    )
    assert mod._wrap_preview_lines(empty, width=40)[-1] == "(no description)"


def _pr_runner(calls: list[list[str]], payload: dict[str, Any]) -> Any:
    git = _open_pr_runner(calls)

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if argv[0] == "gh":
            calls.append(list(argv))
            return _proc(stdout=json.dumps(payload))
        return git(argv, cwd)

    return runner


def test_fetch_and_collect_take_only_trusted_authors_from_this_repository(tmp_path: Path) -> None:
    mod = _module()
    base = {
        "number": 42, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefName": "feat/x",
        "headRefOid": "deadbeef1234", "title": "Feat X", "url": "", "body": "",
    }
    for extra, parks in (
        ({"author": {"login": "Alice"}, "isCrossRepository": False}, False),
        ({"author": {"login": "stranger"}, "isCrossRepository": False}, True),
        ({"author": {"login": "alice"}, "isCrossRepository": True}, True),
    ):
        calls: list[list[str]] = []
        trusted_runner = _pr_runner(calls, {**base, **extra})

        rc, _, msg = mod.fetch_pr(
            pr_number=42, base="main", remote="origin", cwd=tmp_path, trusted_authors=["alice"], runner=trusted_runner
        )
        assert (rc == 75) is parks, msg
        assert any(c[:2] == ["git", "fetch"] for c in calls) is not parks

    stranger = mod._parse_pr({**base, "author": {"login": "stranger"}})
    assert mod.untrusted_reason(stranger, []) is None  # no list: every pull request may land
    assert "not a trusted author" in (mod.untrusted_reason(stranger, ["alice"]) or "")


def test_collect_on_a_shared_board_leaves_another_repos_task_alone(tmp_path: Path) -> None:
    """Two repos number their pull requests alike: with `--match-label` PR 5 of one never takes the
    task that holds `pr:5` of the other."""
    pr = {
        "number": 5, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefName": "feat/x",
        "headRefOid": "deadbeef1234", "title": "Feat X", "url": "", "body": "", "author": {"login": "me"},
    }
    (tmp_path / "prs.json").write_text(json.dumps([pr]))
    forge = tmp_path / "forge"
    forge.write_text(f'#!/bin/sh\ncat "{tmp_path}/prs.json"\n')
    forge.chmod(0o755)
    workflow = tmp_path / "wf.yaml"
    workflow.write_text((ROOT / "examples" / "recipes" / "pr_land.yaml").read_text(encoding="utf-8"))
    board = tmp_path / "tasks.yaml"
    other = {"id": "T-1", "title": "Other", "status": "todo", "labels": ["repo:other", "pr:5"]}
    board.write_text(yaml.safe_dump({"tasks": [other]}))

    rc = _module().main([
        "collect", "--workflow", str(workflow), "--tasks", str(board), "--repo", str(tmp_path),
        "--forge-cmd", str(forge), "--all", "--label", "repo:mine", "--match-label", "repo:mine",
    ])

    assert rc == 0
    tasks = {t["id"]: t for t in yaml.safe_load(board.read_text())["tasks"]}
    assert (tasks["T-1"]["status"], tasks["T-1"]["labels"]) == ("todo", ["repo:other", "pr:5"])
    created = [t for i, t in tasks.items() if i != "T-1"]
    assert len(created) == 1
    assert {"repo:mine", "pr:5"} <= set(created[0]["labels"])


_FORK_BY_STRANGER = {
    "number": 44, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefName": "feat/x",
    "headRefOid": "deadbeef1234", "title": "Feat X", "url": "", "body": "",
    "author": {"login": "stranger"}, "isCrossRepository": True,
}

# no option at all, and the value the recipe passes while `$DOP_TRUSTED_AUTHOR` is unset
_TRUSTS_NOBODY_ELSE: list[list[str]] = [[], ["--trusted-author", "_none_"], ["--trusted-author", "alice"]]


@pytest.mark.parametrize("trust", _TRUSTS_NOBODY_ELSE)
def test_collect_refuses_a_fork_by_an_unknown_author(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], trust: list[str]
) -> None:
    board = tmp_path / "tasks.yaml"
    board.write_text(yaml.safe_dump({"tasks": []}))

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return _proc(stdout=json.dumps([_FORK_BY_STRANGER]))

    rc = _module().main(
        ["collect", "--workflow", str(ROOT / "examples" / "recipes" / "pr_land.yaml"), "--tasks", str(board),
         "--repo", str(tmp_path), "--all", *trust],
        runner=runner,
    )

    assert rc == 0
    assert yaml.safe_load(board.read_text())["tasks"] == []
    assert "comes from a fork" in capsys.readouterr().err


@pytest.mark.parametrize("trust", _TRUSTS_NOBODY_ELSE)
def test_fetch_refuses_a_fork_by_an_unknown_author(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], trust: list[str]
) -> None:
    calls: list[list[str]] = []

    rc = _module().main(
        ["fetch", "--pr", "44", "--base", "main", "--repo", str(tmp_path), *trust],
        runner=_pr_runner(calls, _FORK_BY_STRANGER),
    )

    assert rc == 75
    assert not any(c[0] == "git" for c in calls)
    assert "comes from a fork" in capsys.readouterr().err


def test_recipe_and_documented_commands_trust_nobody_by_default() -> None:
    option = '--trusted-author "${DOP_TRUSTED_AUTHOR:-_none_}"'
    recipe = ROOT / "examples" / "recipes" / "pr_land.yaml"
    page = (ROOT / "docs" / "recipes" / "pr-landing.md").read_text(encoding="utf-8")
    assert option in load_workflow(recipe).modules["fetch-pr"].cmd
    # shell commands, with their continuation lines joined
    for text in (recipe.read_text(encoding="utf-8"), page):
        commands = [line for line in re.sub(r"\s*\\\n\s*", " ", text).splitlines() if "pr_land.py collect --" in line]
        assert commands
        assert all(option in command for command in commands), commands
