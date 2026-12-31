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


def _faulty_view(fault: str, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    if fault == "not-found":
        raise FileNotFoundError(2, "No such file or directory", argv[0])
    if fault == "undecodable":
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    return _proc(stdout={"not-json": "Update available!", "not-an-object": "[]"}[fault])


_VIEW_FAULTS = [
    ("not-json", "answered without readable JSON"),
    ("not-an-object", "answered without readable JSON"),
    ("undecodable", "answered without readable JSON"),
    ("not-found", "could not be started"),
]


@pytest.mark.parametrize(("fault", "said"), _VIEW_FAULTS)
def test_close_parks_when_the_view_of_a_pull_request_is_unusable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fault: str, said: str
) -> None:
    mod = _module()
    calls: list[list[str]] = []

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return _faulty_view(fault, argv)

    rc = mod.main(["close", "--pr", "42", "--wave", "wave-1", "--head-sha", "aaa111", "--repo", str(tmp_path)], runner=runner)
    assert rc == 75
    assert f"gh pr view #42 {said}" in capsys.readouterr().err
    assert len(calls) == 1


def test_close_parks_when_the_forge_command_cannot_be_parsed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _module()
    rc = mod.main(["close", "--pr", "42", "--wave", "wave-1", "--forge-cmd", "gh '", "--repo", str(tmp_path)])
    assert rc == 75
    assert "could not be started" in capsys.readouterr().err


@pytest.mark.parametrize(("fault", "said"), _VIEW_FAULTS)
def test_close_wave_leaves_an_unusable_pull_request_open_and_closes_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, fault: str, said: str
) -> None:
    mod = _module()
    monkeypatch.setattr(mod, "landed_pull_requests", lambda *_: [(42, "aaa111", "run-1"), (43, "bbb222", "run-3")])
    closed: list[str] = []

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if argv[2] == "view" and argv[3] in ("42", "wave/wave-1"):
            return _faulty_view(fault, argv)
        if argv[2] == "view":
            return _proc(stdout=json.dumps({"state": "OPEN", "headRefOid": "bbb222"}))
        closed.append(argv[3])
        return _proc()

    rc = mod.main(
        ["close", "--wave", "wave-1", "--reference-branch", "wave/wave-1", "--repo", str(tmp_path)], runner=runner
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert f"left open: gh pr view #42 {said}" in out
    assert "(run run-1)" in out
    assert closed == ["43"]


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (PermissionError(13, "Permission denied"), "could not be started"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "answered with undecodable output"),
    ],
)
def test_close_parks_when_the_close_call_itself_faults(tmp_path: Path, error: Exception, said: str) -> None:
    mod = _module()

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if "view" in argv:
            return _proc(stdout=json.dumps({"state": "OPEN", "headRefOid": "aaa111"}))
        raise error

    rc, msg = mod.close_pr(pr_number=42, head_sha="aaa111", wave_id="wave-1", commit="", cwd=tmp_path, runner=runner)
    assert rc == 75
    assert f"gh pr close #42 {said}" in msg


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


def _pr(mod: ModuleType, number: int, title: str = "Change", body: str = "") -> Any:
    return mod.PullRequest(
        number=number, title=title, body=body, url="", base_ref="main", head_ref="x", head_sha="s", is_draft=False
    )


def _collect(tmp_path: Path, tasks: list[dict[str, Any]], prs: list[tuple[int, str]]) -> dict[str, dict[str, Any]]:
    """Run `collect --all` over `(number, title)` pull requests and return the board's tasks by id."""
    board = tmp_path / "tasks.yaml"
    board.write_text(yaml.safe_dump({"tasks": tasks}))
    payload = [{"number": n, "title": title, "body": "", "baseRefName": "main"} for n, title in prs]

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return _proc(stdout=json.dumps(payload))

    workflow = str(ROOT / "examples" / "recipes" / "pr_land.yaml")
    rc = _module().main(
        ["collect", "--workflow", workflow, "--tasks", str(board), "--repo", str(tmp_path), "--all"], runner=runner
    )
    assert rc == 0
    return {t["id"]: t for t in yaml.safe_load(board.read_text())["tasks"]}


def test_collect_queues_one_of_two_pull_requests_that_name_one_task(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The forge lists the newest first; the lower number is queued."""
    task = {"id": "TASK-1", "title": "One", "status": "todo", "labels": []}
    tasks = _collect(tmp_path, [task], [(42, "TASK-1: again"), (41, "TASK-1: first")])

    assert list(tasks) == ["TASK-1"]
    assert (tasks["TASK-1"]["status"], tasks["TASK-1"]["labels"]) == ("ready", ["pr:41", "tier:standard"])
    out, err = capsys.readouterr()
    assert "PR #41" in out
    assert "PR #42" not in out
    assert "not queued: PR #42: TASK-1 already carries pr:41" in err


@pytest.mark.parametrize(
    ("status", "labels", "number"),
    [
        ("todo", ["pr:41"], 42),  # a task queued by an earlier run
        ("done", ["pr:41"], 42),
        ("todo", ["pr:41", "pr:42"], 42),  # `classify` reads the first label only
    ],
)
def test_collect_changes_nothing_for_a_task_that_carries_another_pull_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str, labels: list[str], number: int
) -> None:
    mod = _module()
    task = Task(id="TASK-1", title="One", status=status, labels=list(labels))
    provider = FakeTaskProvider([task])
    # matched by hand where the text alone would not match, so the queueing itself is under test
    result = mod.apply_selection([mod.Candidate(pr=_pr(mod, number), task=task)], provider)

    assert (result.updated, result.created) == ((), ())
    assert [pr.number for pr, _ in result.refused] == [number]
    assert "already carries pr:41" in result.refused[0][1]
    after = provider.get_task("TASK-1")
    assert (after.status, after.labels, after.tier) == (status, labels, None)


@pytest.mark.parametrize("status", ["done", "in_review"])
def test_a_mention_reopens_no_finished_task(tmp_path: Path, status: str) -> None:
    finished = {"id": "TASK-2", "title": "Two", "status": status, "labels": []}
    tasks = _collect(tmp_path, [finished], [(7, "Follow-up to TASK-2")])

    assert (tasks["TASK-2"]["status"], tasks["TASK-2"]["labels"]) == (status, [])
    assert [t["labels"][0] for i, t in tasks.items() if i != "TASK-2"] == ["pr:7"]


@pytest.mark.parametrize("status", ["done", "in_review"])
def test_a_finished_task_gives_way_to_an_open_one_and_keeps_its_own_pull_request(status: str) -> None:
    mod = _module()
    finished = Task(id="TASK-2", title="Two", status=status, labels=["pr:5"])
    unfinished = Task(id="TASK-3", title="Three", status="todo")
    tasks = [finished, unfinished]

    assert mod.match_task_for_pr(_pr(mod, 7, "Follow-up to TASK-2", "Task: TASK-3"), tasks) is unfinished
    assert mod.match_task_for_pr(_pr(mod, 5), tasks) is finished  # by label, whatever the text says


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("TASK-1: fix", ""),
        ("Fix the parser (task-1)", ""),
        ("Fix", "Summary.\r\n\r\nTask: TASK-1\r\n"),
        ("Fix", "Closes: task-1"),
        ("Fix", "Task: TASK-9, TASK-1"),
        ("Fix", "Reviewed-by: someone\nRefs:TASK-1"),
        ("Fix", "Dopflow: TASK-1 | 20261226-0729-74e0 | joke"),
        ("Fix", "Dopflow: TASK-9, TASK-1 | run | joke"),
        ("Fix", "Dopflow: TASK-9 TASK-1 | run | joke"),
        ("Fix", "Task: TASK-1 (parser)"),
        ("Fix", "Task: `TASK-1`"),
        ("Fix", "Task: TASK-1."),
        ("Fix", "Task: #TASK-1"),
    ],
)
def test_a_mention_in_the_title_or_a_trailer_counts(title: str, body: str) -> None:
    mod = _module()
    task = Task(id="TASK-1", title="One", status="todo")
    assert mod.match_task_for_pr(_pr(mod, 7, title, body), [task]) is task


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Fix", "This builds on TASK-1."),
        ("Fix", "TASK-1"),
        ("Fix", "- Task: TASK-1"),
        ("Fix", "    Task: TASK-1"),
        ("Fix", "Note: TASK-1 is unrelated"),
        ("Fix", "Note: TASK-1, which is done"),
        ("Fix", "Note: see | TASK-1"),
        ("Fix", "Follow-up to: TASK-1"),
        ("Fix", "Task: TASK-10"),
        ("TASK-1.2: subtask", "Task: TASK-1.2"),
    ],
)
def test_a_mention_anywhere_else_counts_for_nothing(title: str, body: str) -> None:
    mod = _module()
    task = Task(id="TASK-1", title="One", status="todo")
    assert mod.match_task_for_pr(_pr(mod, 7, title, body), [task]) is None


def test_the_title_wins_over_a_trailer() -> None:
    mod = _module()
    tasks = [Task(id="TASK-1", title="One"), Task(id="TASK-2", title="Two")]
    assert mod.match_task_for_pr(_pr(mod, 7, "TASK-2: fix", "Depends-on: TASK-1"), tasks) is tasks[1]


@pytest.mark.parametrize("status", ["done", "in_review"])
def test_a_second_pull_request_stays_refused_once_the_task_is_finished(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    task = {"id": "TASK-1", "title": "One", "status": "todo", "labels": []}
    queued = _collect(tmp_path, [task], [(41, "TASK-1: first"), (42, "TASK-1: again")])
    capsys.readouterr()

    tasks = _collect(tmp_path, [{**queued["TASK-1"], "status": status}], [(42, "TASK-1: again")])

    assert list(tasks) == ["TASK-1"]
    assert (tasks["TASK-1"]["status"], tasks["TASK-1"]["labels"]) == (status, ["pr:41", "tier:standard"])
    assert "not queued: PR #42: TASK-1 already carries pr:41" in capsys.readouterr().err


def test_a_later_pull_request_label_matches_without_a_mention() -> None:
    mod = _module()
    task = Task(id="TASK-1", title="One", status="todo", labels=["pr:41", "pr:42"])
    assert mod.match_task_for_pr(_pr(mod, 42, "Fix parser"), [task]) is task


@pytest.mark.parametrize(
    ("status", "labels", "reason"),
    [
        ("done", [], "TASK-1 is done"),
        ("in_review", [], "TASK-1 is in_review"),
        ("ready", ["pr:41"], "TASK-1 already carries pr:41"),
    ],
)
def test_collect_reads_the_board_again_after_the_picker(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    labels: list[str],
    reason: str,
) -> None:
    mod = _module()
    board = tmp_path / "tasks.yaml"
    task = {"id": "TASK-1", "title": "One", "status": "in_progress", "labels": []}
    board.write_text(yaml.safe_dump({"tasks": [task]}))

    def picker(candidates: Sequence[Any], base: str) -> list[Any]:
        board.write_text(yaml.safe_dump({"tasks": [{**task, "status": status, "labels": labels}]}))
        return list(candidates)

    monkeypatch.setattr(mod, "select_candidates_plain", picker)
    monkeypatch.setattr(mod, "select_candidates_curses", picker)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    payload = [{"number": 42, "title": "TASK-1: x", "body": "", "baseRefName": "main"}]

    rc = mod.main(
        ["collect", "--workflow", str(ROOT / "examples" / "recipes" / "pr_land.yaml"), "--tasks", str(board),
         "--repo", str(tmp_path)],
        runner=lambda argv, cwd: _proc(stdout=json.dumps(payload)),
    )

    assert rc == 0
    after = yaml.safe_load(board.read_text())["tasks"]
    assert [(t["status"], t["labels"]) for t in after] == [(status, labels)]
    assert f"not queued: PR #42: {reason}" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    ["Task: TASK-3\nDepends-on: TASK-1", "Depends-on: TASK-1\nTask: TASK-3", "Refs: TASK-3\nDepends-on: TASK-1"],
)
def test_the_task_trailer_then_text_order_decides_between_trailers(body: str) -> None:
    mod = _module()
    tasks = [Task(id="TASK-1", title="One"), Task(id="TASK-3", title="Three")]
    assert mod.match_task_for_pr(_pr(mod, 7, "Fix parser", body), tasks) is tasks[1]


def _task(task_id: str, *labels: str, status: str = "todo") -> dict[str, Any]:
    return {"id": task_id, "title": task_id, "status": status, "labels": list(labels)}


@pytest.mark.parametrize("queued", [[], ["pr:41"]], ids=["queued-now", "queued-before"])
@pytest.mark.parametrize(
    "title",
    [
        "TASK-3: printer, on top of TASK-1",
        "Printer on top of TASK-1 (TASK-3)",
    ],
)
def test_collect_queues_a_pull_request_of_a_stack_for_its_own_task(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], queued: list[str], title: str
) -> None:
    board = [_task("TASK-1", *queued), _task("TASK-3")]
    tasks = _collect(tmp_path, board, [(50, title), (41, "TASK-1: parser")])

    assert list(tasks) == ["TASK-1", "TASK-3"]
    assert tasks["TASK-1"]["labels"][0] == "pr:41"
    assert (tasks["TASK-3"]["status"], tasks["TASK-3"]["labels"]) == ("ready", ["pr:50", "tier:standard"])
    assert "not queued" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("title", "body", "labels", "expected"),
    [
        # the order of the title's text decides, not the board's
        ("TASK-3: printer, on top of TASK-1", "", [], "TASK-3"),
        ("TASK-1: parser, before TASK-3", "", [], "TASK-1"),
        # a `Task:` trailer names the pull request's own task before the title does
        ("Printer on top of TASK-1", "Task: TASK-3", [], "TASK-3"),
        ("TASK-3: printer", "Depends-on: TASK-1", [], "TASK-3"),
        # a task without a `pr:` label comes before one with another pull request's
        ("Printer", "Task: TASK-1\nRefs: TASK-3", ["pr:41"], "TASK-3"),
        ("TASK-1: again", "", ["pr:41"], "TASK-1"),
    ],
)
def test_the_own_task_of_a_pull_request_that_names_several(
    title: str, body: str, labels: list[str], expected: str
) -> None:
    mod = _module()
    tasks = [Task(id="TASK-1", title="One", labels=labels), Task(id="TASK-3", title="Three")]
    match = mod.match_task_for_pr(_pr(mod, 50, title, body), tasks)
    assert match is not None and match.id == expected


@pytest.mark.parametrize(
    ("title", "body"),
    [("Fix", "Task: #13"), ("Fix", "Task: `#13`"), ("Fix", "Closes: #13"), ("Fix (#13)", ""), ("Fix", "Task: 13")],
)
def test_a_mention_matches_a_task_whose_id_starts_with_a_hash(tmp_path: Path, title: str, body: str) -> None:
    mod = _module()
    task = Task(id="#13", title="Thirteen", status="todo")
    assert mod.match_task_for_pr(_pr(mod, 7, title, body), [task]) is task


def test_close_returns_the_exit_code_of_a_failed_pr_view(tmp_path: Path) -> None:
    mod = _module()

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return _proc(stderr="not authenticated", rc=4)

    rc, msg = mod.close_pr(pr_number=42, head_sha="aaa111", wave_id="wave-1", commit="", cwd=tmp_path, runner=runner)

    assert rc == 4
    assert "gh pr view #42 failed: not authenticated" in msg


def test_close_returns_the_exit_code_of_a_failed_pr_close(tmp_path: Path) -> None:
    mod = _module()

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if "view" in argv:
            return _proc(stdout=json.dumps({"state": "OPEN", "headRefOid": "aaa111"}))
        return _proc(stderr="not permitted", rc=4)

    rc, msg = mod.close_pr(pr_number=42, head_sha="aaa111", wave_id="wave-1", commit="", cwd=tmp_path, runner=runner)

    assert rc == 4
    assert "gh pr close #42 failed: not permitted" in msg


@pytest.mark.parametrize(
    ("error", "prefix"),
    [
        (
            FileNotFoundError(2, "No such file or directory", "git"),
            "Closed PR #42; deleting its branch feat/42 failed: git push could not be started",
        ),
        (
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
            "Closed PR #42; whether its branch feat/42 was deleted is unknown: git push answered with undecodable output",
        ),
    ],
)
def test_close_wave_names_a_faulty_branch_deletion_and_closes_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, error: Exception, prefix: str
) -> None:
    mod = _module()
    monkeypatch.setattr(mod, "landed_pull_requests", lambda *_: [(42, "aaa111", "run-1"), (43, "aaa111", "run-3")])

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if argv[0] == "git" and argv[-1] == "feat/42":
            raise error
        if "view" in argv:
            return _proc(stdout=json.dumps({"state": "OPEN", "headRefOid": "aaa111", "headRefName": f"feat/{argv[3]}"}))
        return _proc()

    rc = mod.main(["close", "--wave", "wave-1", "--delete-branch", "--repo", str(tmp_path)], runner=runner)

    out = capsys.readouterr().out
    assert rc == 0
    assert prefix in out
    assert "(run run-1)" in out
    assert "Closed PR #43 and deleted its branch feat/43 (run run-3)" in out


def test_close_pr_deletes_branch_when_remote_hook_prints_non_utf8(tmp_path: Path) -> None:
    mod = _module()

    def git(*args: str, cwd: Path = tmp_path) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=a", "-c", "user.email=a@b", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q", "--bare", "r.git")
    git("init", "-q", "-b", "main", "w")
    w = tmp_path / "w"
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=w)
    git("remote", "add", "origin", str(tmp_path / "r.git"), cwd=w)
    git("push", "-q", "origin", "main", "main:feat/1", cwd=w)
    hook = tmp_path / "r.git" / "hooks" / "post-receive"
    hook.write_text("#!/bin/sh\nprintf 'gel\\366scht\\n'\n", encoding="utf-8")
    hook.chmod(0o755)
    forge = tmp_path / "forge"
    forge.write_text(
        '#!/bin/sh\n[ "$2" = view ] && echo \'{"state":"OPEN","headRefOid":"a","headRefName":"feat/1"}\'\nexit 0\n',
        encoding="utf-8",
    )
    forge.chmod(0o755)

    rc, msg = mod.close_pr(
        pr_number=1, head_sha="a", wave_id="w", commit="", cwd=w, forge_cmd=str(forge), delete_branch=True
    )

    assert (rc, msg) == (0, "Closed PR #1 and deleted its branch feat/1")
    assert "refs/heads/feat/1" not in git("ls-remote", "--heads", "origin", cwd=w)
