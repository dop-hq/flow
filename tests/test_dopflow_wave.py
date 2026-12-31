"""dopflow.yaml runs dopflow's own waves as wave runs (ADR-0005): the entry flow queues pull requests
when a terminal is attached, holds a live pool over `wave.units` whose units take the `build` or the
`pr-land` arm, gates the integrated wave lane before landing, lands each unit on the wave lane and
the wave on its integration branch through `scheduler.land`, and opens the wave's pull request."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import build_plan, render_template
from dopflow.engine.wave import wave_lane
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeSkippedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    PoolEndedEvent,
    PoolStartedEvent,
    WhenEvaluatedEvent,
    list_run_journals,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.schema import load_workflow
from dopflow.testing import FakeRunnerAdapter
from dopflow.validation import validate_workflow

REPO = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    full_env = {**os.environ, **env} if env else None
    res = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=full_env)
    return res.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    for key, val in [("user.name", "t"), ("user.email", "t@t")]:
        _git(repo, "config", key, val)
    (repo / "README.md").write_text("dopflow\n", encoding="utf-8")
    (repo / "check.sh").write_text("test -f README.md\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _wave_workflow(path: Path, *, land_branch: bool = False, collect: bool = False, forge: bool = False) -> None:
    """dopflow.yaml as shipped, with a yaml board, fast scratch gates, scripts/commit.sh and the PR
    recipe pointed at this repo, the forge steps writing `forge.log` beside the workflow instead of
    calling gh, and agent prompts that identify the module for the stub runner. Without `land_branch`
    the wave lands on the base checkout; without `collect` the entry flow does not queue PRs; with
    `forge` the forge steps run their real scripts against `$DOP_FORGE_CMD`."""
    doc = yaml.safe_load((REPO / "dopflow.yaml").read_text(encoding="utf-8"))
    doc["tasks"] = {**doc["tasks"], "provider": "yaml", "options": {}}
    doc["intake"].pop("labels")  # the test boards hold one project's tasks
    if not land_branch:
        doc["scheduler"].pop("land_branch")
    if not collect:
        doc["flows"]["wave"] = [s for s in doc["flows"]["wave"] if s.get("use") != "collect-prs"]
    modules = doc["modules"]
    recipe = shlex.quote(str(REPO / "examples" / "recipes" / "pr_land.py"))
    for name in ("classify", "fetch-pr"):
        modules[name]["cmd"] = modules[name]["cmd"].replace(
            "python3 examples/recipes/pr_land.py", f"{shlex.quote(sys.executable)} {recipe}"
        )
    exe = shlex.quote(sys.executable)
    if forge:
        for name in ("wave-pr", "close-prs"):
            modules[name]["cmd"] = (
                modules[name]["cmd"]
                .replace("uv run --quiet python scripts/wave-pr.py", f"{exe} {shlex.quote(str(REPO / 'scripts' / 'wave-pr.py'))}")
                .replace("uv run --quiet python examples/recipes/pr_land.py", f"{exe} {recipe}")
            )
    else:
        log = shlex.quote(str(path.parent / "forge.log"))
        modules["wave-pr"]["cmd"] = f"echo wave-pr {{{{wave.land_branch}}}} >> {log}"
        modules["close-prs"]["cmd"] = f"echo close-prs {{{{wave.id}}}} >> {log}"
    modules["gate"]["cmd"] = "sh check.sh"
    modules["wave-gate"]["cmd"] = modules["wave-gate"]["cmd"].replace("sh scripts/gate.sh", "sh check.sh")
    modules["base-gate"]["cmd"] = "cd {{base.dir}} && sh check.sh"
    for name in ("commit", "commit-with-message", "reword-last-commit", "land-commit"):
        if name in modules:
            modules[name]["cmd"] = modules[name]["cmd"].replace("scripts/commit.sh", str(REPO / "scripts" / "commit.sh"))
    for name, mod in modules.items():
        if mod["type"] == "agent":
            mod["prompt"] = name
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _set_gate(doc: dict[str, Any], cmd: str) -> None:
    """Make `cmd` the checks of the unit and land gates and of `wave/gate` in a `_wave_workflow`."""
    modules = doc["modules"]
    modules["gate"]["cmd"] = cmd
    assert "sh check.sh" in modules["wave-gate"]["cmd"]
    modules["wave-gate"]["cmd"] = modules["wave-gate"]["cmd"].replace("sh check.sh", f"sh -c {shlex.quote(cmd)}")


def _policy(path: Path) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "accounts": {
                    "stub-main": {
                        "harness": "wave-stub",
                        "max_concurrent": 2,
                        "models": {
                            "task": {"mechanical": "m-mech", "standard": "m-std", "reasoning": "m-reas"},
                            "review": {"mechanical": "r-mech", "standard": "r-std", "reasoning": "r-reas"},
                        },
                    }
                },
                "routes": {
                    "task:mechanical": ["stub-main"],
                    "task:standard": ["stub-main"],
                    "task:reasoning": ["stub-main"],
                    "review:mechanical": ["stub-main"],
                    "review:standard": ["stub-main"],
                    "review:reasoning": ["stub-main"],
                },
            }
        ),
        encoding="utf-8",
    )


class _WaveStub:
    def __init__(self, *, conflict_repo: Path | None = None, reject_first_resolve: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.conflict_repo = conflict_repo
        self.reject_first_resolve = reject_first_resolve
        self._conflicted = False
        self._resolve_attempts = 0
        self._resolve_reviews = 0

    async def __call__(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        module = req.prompt.strip()
        task_id = req.env.get("DOP_TASK_ID", "")
        self.calls.append((module, task_id))
        outputs: dict[str, Any] = {}
        if module == "implement":
            (req.cwd / f"{task_id}.txt").write_text(f"implemented {task_id}\n", encoding="utf-8")
            if self.conflict_repo is not None and task_id == "TASK-2":
                (req.cwd / "README.md").write_text("dopflow from TASK-2\n", encoding="utf-8")
                if not self._conflicted:
                    self._conflicted = True
                    (self.conflict_repo / "README.md").write_text("dopflow from main\n", encoding="utf-8")
                    _git(self.conflict_repo, "add", "README.md")
                    _git(self.conflict_repo, "commit", "-qm", "Upstream edit on main")
            outputs = {"implement.summary": f"Implemented {task_id}."}
        elif module == "resolve-conflicts":
            self._resolve_attempts += 1
            if self._resolve_attempts == 1:
                assert "<<<<<<<" in (req.cwd / "README.md").read_text(encoding="utf-8")
                text = "dopflow from TASK-2\n" if self.reject_first_resolve else "dopflow from main\ndopflow from TASK-2\n"
                (req.cwd / "README.md").write_text(text, encoding="utf-8")
                _git(req.cwd, "add", "README.md")
                _git(req.cwd, "rebase", "--continue", env={"GIT_EDITOR": "true"})
            elif self._resolve_attempts == 2:
                # leaves the fix uncommitted first: rebase-check must fail and send the session back
                (req.cwd / "README.md").write_text("dopflow from main\ndopflow from TASK-2\n", encoding="utf-8")
            else:
                _git(req.cwd, "commit", "-q", "-a", "--amend", "--no-edit")
        elif module == "review":
            outputs = {"review.findings": [], "review.criteria": [], "review.summary": "Looks good."}
        elif module == "resolve-review":
            self._resolve_reviews += 1
            findings = (
                [{"file": "README.md", "line": 1, "severity": "high", "body": "main's line was dropped"}]
                if self.reject_first_resolve and self._resolve_reviews == 1
                else []
            )
            outputs = {"resolve.findings": findings}
        elif module == "security-review":
            outputs = {"security.findings": []}
        elif module in ("commit-message", "land-commit-message", "lane-commit-message"):
            outputs = {"commit.message": f"Implement {task_id}\n\nAdds {task_id}.txt."}
        out_dir = req.env.get("DOP_OUTPUT_DIR")
        for key, value in outputs.items():
            assert out_dir, f"{module} declares outputs but has no DOP_OUTPUT_DIR"
            (Path(out_dir) / f"{key}.json").write_text(json.dumps(value), encoding="utf-8")
        return SessionResult(ok=True, session_id=f"s-{module}-{task_id}-{len(self.calls)}", text="ok")


@pytest.fixture
def wave_stub() -> Iterator[_WaveStub]:
    stub = _WaveStub()
    adapter = FakeRunnerAdapter("wave-stub", stub)
    register_harness("wave-stub", lambda **_: adapter)
    try:
        yield stub
    finally:
        unregister_harness("wave-stub")


# ------------------------------------------------------------------ AC #1: wave workflow & validation


def test_dopflow_yaml_entry_flow_holds_a_pool_over_wave_units_and_validates() -> None:
    wf_path = REPO / "dopflow.yaml"
    wf = load_workflow(wf_path)
    assert wf.is_wave
    assert wf.scheduler.concurrency is None
    assert wf.scheduler.land == "land"

    entry_steps = wf.flows[wf.entry]
    pools = [s for s in entry_steps if s.type == "pool"]
    assert len(pools) == 1
    pool = pools[0]
    assert pool.items == "wave.units"
    assert pool.intake == "live"
    assert pool.run == "unit"
    assert entry_steps[0].use == "collect-prs"
    assert wf.modules["collect-prs"].interactive and wf.modules["collect-prs"].on_detached == "skip"
    route = wf.flows["unit"][1]
    assert (route.type, route.by, route.cases) == ("switch", "classify.mode", {"build": "build", "land-pr": "pr-land"})
    assert wf.scheduler.land_branch == "wave/{{wave.id}}"
    assert pool.land_per is None  # default (`unit`)
    assert (pool.concurrency or 1) >= 1

    # wave-wide gate runs on the integrated wave lane after the pool
    pool_idx = entry_steps.index(pool)
    after_pool = entry_steps[pool_idx + 1 :]
    assert [(s.step_id, s.use) for s in after_pool] == [("gate", "wave-gate")]

    report = validate_workflow(wf, wf_path.parent)
    assert report.errors == [] and report.warnings == []

    cli = CliRunner()
    res = cli.invoke(app, ["validate", str(wf_path), "--policy", str(REPO / "examples" / "policy.yaml")])
    assert res.exit_code == 0, res.output
    assert "warning" not in res.output

    plan = build_plan(wf)
    assert plan.problems == []


# ------------------------------------------------------------------ a wave lands on its integration branch


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_dopflow_yaml_lands_a_wave_on_its_integration_branch_and_opens_its_pull_request(
    tmp_path: Path, wave_stub: _WaveStub
) -> None:
    repo = _repo(tmp_path)
    main_before = _git(repo, "rev-parse", "main")
    wf = tmp_path / "dopflow.yaml"
    pol = tmp_path / "policy.yaml"
    tasks = tmp_path / "tasks.yaml"
    runs = tmp_path / "runs"
    _wave_workflow(wf, land_branch=True, collect=True)
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"},
                    {"id": "TASK-2", "title": "Second task", "status": "ready", "tier": "standard"},
                ]
            }
        ),
        encoding="utf-8",
    )

    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "run",
            str(wf),
            "--policy",
            str(pol),
            "--tasks",
            str(tasks),
            "--repo",
            str(repo),
            "--runs-dir",
            str(runs),
        ],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output

    journals = list_run_journals(runs)
    wave_journals = [j for j in journals if j.reconstruct().wave_units is not None]
    unit_journals = [j for j in journals if j.reconstruct().wave_units is None]
    assert len(wave_journals) == 1
    assert len(unit_journals) == 2

    wave_journal = wave_journals[0]
    wave_state = wave_journal.reconstruct()
    assert wave_state.status == "completed"
    wave_events = wave_journal.read_events()
    assert any(isinstance(e, PoolStartedEvent) and e.units == ["TASK-1", "TASK-2"] for e in wave_events)
    assert any(isinstance(e, PoolEndedEvent) and e.landed == ["TASK-1", "TASK-2"] and e.not_landed == [] for e in wave_events)

    # without a terminal the PR picker is skipped with a warning, and the wave goes on
    skipped = [e for e in wave_events if isinstance(e, NodeSkippedEvent)]
    assert [e.node_id for e in skipped] == ["wave/collect-prs"]
    assert "skipped wave/collect-prs" in res.output

    # wave-wide gate ran on the integrated wave lane, and the wave's pull request and the closing of
    # the pull requests it carries ran on the integration branch, whose tree that gate passed on
    wave_completed_nodes = [e.node_id for e in wave_events if isinstance(e, NodeCompletedEvent)]
    assert "wave/gate" in wave_completed_nodes
    assert "land/merge" in wave_completed_nodes
    assert "land/base-gate" not in wave_completed_nodes
    branch = f"wave/{wave_journal.run_id}"
    forge = (tmp_path / "forge.log").read_text(encoding="utf-8").splitlines()
    assert forge == [f"wave-pr {branch}", f"close-prs {wave_journal.run_id}"]

    # unit runs landed on the wave lane without repeating base-gate on the wave lane
    for uj in unit_journals:
        assert uj.reconstruct().status == "completed"
        assert uj.reconstruct().wave_run == wave_journal.run_id
        unit_nodes = [e.node_id for e in uj.read_events() if isinstance(e, NodeCompletedEvent)]
        assert "unit/classify" in unit_nodes and "build/implement" in unit_nodes
        assert "land/merge" in unit_nodes
        assert "land/base-gate" not in unit_nodes
        assert "land/wave-pr" not in unit_nodes

    # both tasks landed on the integration branch with Dopflow trailers and transitioned to done;
    # the base checkout's main stays where it was
    assert _git(repo, "rev-parse", "main") == main_before
    assert not (repo / "TASK-1.txt").exists()
    assert _git(repo, "show", f"{branch}:TASK-1.txt") == "implemented TASK-1"
    assert _git(repo, "show", f"{branch}:TASK-2.txt") == "implemented TASK-2"
    trailers = _git(repo, "log", f"{branch}~2..{branch}", "--format=%(trailers:key=Dopflow,valueonly)")
    assert "TASK-1 |" in trailers and "TASK-2 |" in trailers

    board = yaml.safe_load(tasks.read_text(encoding="utf-8"))["tasks"]
    assert {t["id"]: t["status"] for t in board} == {"TASK-1": "done", "TASK-2": "done"}
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_dopflow_yaml_only_flag_runs_a_single_task_wave(
    tmp_path: Path, wave_stub: _WaveStub
) -> None:
    repo = _repo(tmp_path)
    wf = tmp_path / "dopflow.yaml"
    pol = tmp_path / "policy.yaml"
    tasks = tmp_path / "tasks.yaml"
    runs = tmp_path / "runs"
    _wave_workflow(wf)
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"},
                    {"id": "TASK-2", "title": "Second task", "status": "ready", "tier": "standard"},
                ]
            }
        ),
        encoding="utf-8",
    )

    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "run",
            str(wf),
            "--only",
            "TASK-2",
            "--policy",
            str(pol),
            "--tasks",
            str(tasks),
            "--repo",
            str(repo),
            "--runs-dir",
            str(runs),
        ],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    wave_journals = [j for j in list_run_journals(runs) if j.reconstruct().wave_units is not None]
    assert len(wave_journals) == 1
    assert wave_journals[0].reconstruct().wave_units == ["TASK-2"]
    assert not (repo / "TASK-1.txt").exists()
    assert (repo / "TASK-2.txt").read_text(encoding="utf-8") == "implemented TASK-2\n"
    board = yaml.safe_load(tasks.read_text(encoding="utf-8"))["tasks"]
    assert {t["id"]: t["status"] for t in board} == {"TASK-1": "ready", "TASK-2": "done"}


_FAKE_GH = """
import json, sys
from pathlib import Path
here = Path(__file__).parent
args = sys.argv[1:]
with (here / "gh.log").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
created = here / "gh-created"
if args[:2] == ["pr", "view"] and args[2] == "7":
    print(json.dumps({
        "number": 7, "state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefName": "feat/x",
        "headRefOid": HEAD, "title": "Add PR7", "url": "https://forge.test/pull/7", "body": "- [ ] Adds PR7.txt",
        "isCrossRepository": False, "author": {"login": "alice"},
    }))
elif args[:2] == ["pr", "view"]:
    if not created.exists():
        sys.exit(1)
    print(json.dumps({"url": "https://forge.test/pull/50"}))
elif args[:2] == ["pr", "create"]:
    created.write_text("1", encoding="utf-8")
    print("https://forge.test/pull/50")
"""


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_dopflow_yaml_lands_a_pull_request_task_and_closes_the_pull_request_after_opening_the_waves(
    tmp_path: Path, wave_stub: _WaveStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOP_TRUSTED_AUTHOR", "alice")
    repo = _repo(tmp_path)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "main")
    # the pull request: one commit on feat/x, which the forge serves as pull/7/head
    _git(repo, "switch", "-q", "-c", "feat/x")
    (repo / "PR7.txt").write_text("from the pull request\n", encoding="utf-8")
    _git(repo, "add", "PR7.txt")
    _git(repo, "commit", "-qm", "Add PR7")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "HEAD:refs/pull/7/head", "HEAD:refs/heads/feat/x")
    _git(repo, "switch", "-q", "main")
    _git(repo, "branch", "-q", "-D", "feat/x")
    gh = tmp_path / "fake_gh.py"
    gh.write_text(f"HEAD = {head!r}\n" + _FAKE_GH, encoding="utf-8")

    wf, pol, tasks, runs = tmp_path / "dopflow.yaml", tmp_path / "policy.yaml", tmp_path / "tasks.yaml", tmp_path / "runs"
    _wave_workflow(wf, land_branch=True, forge=True)
    _policy(pol)
    task = {"id": "TASK-7", "title": "Add PR7", "status": "ready", "tier": "standard", "labels": ["pr:7"]}
    tasks.write_text(yaml.safe_dump({"tasks": [task]}), encoding="utf-8")
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--policy", str(pol), "--tasks", str(tasks), "--repo", str(repo), "--runs-dir", str(runs)],
        env={"COLUMNS": "200", "DOP_FORGE_CMD": f"{sys.executable} {gh}"},
    )
    assert res.exit_code == 0, res.output

    (wave_journal,) = [j for j in list_run_journals(runs) if j.reconstruct().wave_units is not None]
    (unit_journal,) = [j for j in list_run_journals(runs) if j.reconstruct().wave_units is None]
    unit_nodes = [e.node_id for e in unit_journal.read_events() if isinstance(e, NodeCompletedEvent)]
    assert "pr-land/fetch-pr" in unit_nodes and "pr-land/security-review" in unit_nodes
    assert not any(n.startswith("build/") for n in unit_nodes)
    assert ("implement", "TASK-7") not in wave_stub.calls
    assert unit_journal.reconstruct().outputs["pr.head_sha"] == head

    # one commit with the unit's trailer carries the pull request's change onto the integration
    # branch, which the forge holds; main stays where it was
    branch = f"wave/{wave_journal.run_id}"
    assert _git(repo, "show", f"{branch}:PR7.txt") == "from the pull request"
    assert _git(repo, "log", "-1", "--format=%(trailers:key=Dopflow,valueonly)", branch).startswith("TASK-7 |")
    assert _git(repo, "rev-list", "--count", f"main..{branch}") == "1"
    assert _git(origin, "rev-parse", branch) == _git(repo, "rev-parse", branch)
    assert not (repo / "PR7.txt").exists()

    calls = [json.loads(line) for line in (tmp_path / "gh.log").read_text(encoding="utf-8").splitlines()]
    verbs = [c[1] for c in calls if c[0] == "pr" and c[1] in ("create", "ready", "close")]
    assert verbs == ["create", "ready", "close"]
    close = next(c for c in calls if c[:2] == ["pr", "close"])
    assert close[2] == "7"
    assert "https://forge.test/pull/50" in close[close.index("--comment") + 1]
    assert yaml.safe_load(tasks.read_text(encoding="utf-8"))["tasks"][0]["status"] == "done"
    # the closed pull request's branch is gone; the forge keeps its head
    assert _git(origin, "branch", "--list", "feat/x") == ""
    assert _git(origin, "rev-parse", "refs/pull/7/head") == head


def test_reword_last_commit_guard_fails_when_head_equals_merge_base(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before_head = _git(repo, "rev-parse", "HEAD")
    (repo / "extra.txt").write_text("uncommitted\n", encoding="utf-8")
    wf = load_workflow(REPO / "dopflow.yaml")
    cmd = render_template(
        wf.modules["reword-last-commit"].cmd or "",
        {"base": {"ref": "main"}, "run": {"id": "run-1"}, "commit": {"message": "Should not commit"}},
        quote=shlex.quote,
    ).replace("scripts/commit.sh", shlex.quote(str(REPO / "scripts" / "commit.sh")))
    res = subprocess.run(
        ["/bin/sh", "-c", cmd],
        cwd=repo,
        env={**os.environ, "DOP_TASK_ID": "TASK-1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert _git(repo, "rev-parse", "HEAD") == before_head


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_dopflow_yaml_parks_on_an_empty_base_repair_and_resume_lands_the_wave(
    tmp_path: Path, wave_stub: _WaveStub
) -> None:
    repo = _repo(tmp_path)
    wf = tmp_path / "dopflow.yaml"
    pol = tmp_path / "policy.yaml"
    tasks = tmp_path / "tasks.yaml"
    runs = tmp_path / "runs"
    _wave_workflow(wf)
    doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
    doc["modules"]["base-gate"]["cmd"] = "cd {{base.dir}} && ! test -e wip.txt"
    wf.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump({"tasks": [{"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"}]}),
        encoding="utf-8",
    )
    # host-only state in the base checkout: the base gate is red, and no lane can change that
    (repo / "wip.txt").write_text("host only\n", encoding="utf-8")
    options = ["--policy", str(pol), "--tasks", str(tasks), "--repo", str(repo), "--runs-dir", str(runs)]
    cli = CliRunner()

    res = cli.invoke(app, ["run", str(wf), *options], env={"COLUMNS": "200"})
    assert res.exit_code != 0, res.output
    wave_journal = next(j for j in list_run_journals(runs) if j.reconstruct().wave_units is not None)
    events = wave_journal.read_events()
    assert wave_journal.reconstruct().status == "interrupted"
    failed = [e for e in events if isinstance(e, NodeFailedEvent) and e.node_id == "repair-base/repair-changed"]
    assert len(failed) == 1 and "without changes" in failed[0].error
    ran = [e.node_id for e in events if isinstance(e, NodeStartedEvent)]
    assert "repair-base/gate" not in ran and "repair-base/land-commit" not in ran
    waits = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert [(e.node_id, e.parks_step) for e in waits] == [("land/base-gate", True)]
    assert "without changes" in waits[0].reason
    board = yaml.safe_load(tasks.read_text(encoding="utf-8"))["tasks"]
    assert board[0]["status"] == "in_review"  # landed on the wave lane: neither done nor blocked
    lane = wave_lane(wave_journal.run_id)
    assert _git(repo, "branch", "--list", f"*{lane}") != ""
    lane_dir = repo / ".dopflow" / "worktrees" / lane
    assert lane_dir.is_dir()

    # still red: the resume gates the base again and runs the repair afresh, and parks again
    repairs = sum(module == "repair" for module, _ in wave_stub.calls)
    res = cli.invoke(app, ["resume", str(wf), *options], env={"COLUMNS": "200"})
    assert res.exit_code != 0, res.output
    assert sum(module == "repair" for module, _ in wave_stub.calls) == repairs + 1
    assert wave_journal.reconstruct().status == "interrupted"

    (repo / "wip.txt").unlink()
    calls_before = list(wave_stub.calls)
    res = cli.invoke(app, ["resume", str(wf), *options], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    assert wave_stub.calls == calls_before  # no agent runs again
    events = wave_journal.read_events()
    assert wave_journal.reconstruct().status == "completed"
    base_gate = [e for e in events if isinstance(e, NodeCompletedEvent) and e.node_id == "land/base-gate"]
    assert len(base_gate) == 1
    board = yaml.safe_load(tasks.read_text(encoding="utf-8"))["tasks"]
    assert board[0]["status"] == "done"
    assert not lane_dir.exists()


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_conflicting_wave_lane_rebase_preserves_unit_commit_messages_and_trailers(
    tmp_path: Path, wave_stub: _WaveStub
) -> None:
    repo = _repo(tmp_path)
    wave_stub.conflict_repo = repo
    wf = tmp_path / "dopflow.yaml"
    pol = tmp_path / "policy.yaml"
    tasks = tmp_path / "tasks.yaml"
    runs = tmp_path / "runs"
    _wave_workflow(wf)
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"},
                    {"id": "TASK-2", "title": "Second task", "status": "ready", "tier": "standard"},
                ]
            }
        ),
        encoding="utf-8",
    )

    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "run",
            str(wf),
            "--policy",
            str(pol),
            "--tasks",
            str(tasks),
            "--repo",
            str(repo),
            "--runs-dir",
            str(runs),
        ],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output

    journals = list_run_journals(runs)
    (wave_journal,) = [j for j in journals if j.reconstruct().wave_units is not None]
    unit_by_task = {j.reconstruct().only_task: j.run_id for j in journals if j.reconstruct().wave_units is None}
    wave_events = wave_journal.read_events()
    assert any(isinstance(e, NodeFailedEvent) and e.node_id == "land/rebase" for e in wave_events)
    wave_completed = [e.node_id for e in wave_events if isinstance(e, NodeCompletedEvent)]
    assert "resolve/resolve-conflicts" in wave_completed
    assert "resolve/resolve-review" in wave_completed
    assert "resolve/lane-commit-message" not in wave_completed
    assert "resolve/reword-last-commit" not in wave_completed

    # both unit commits kept their own messages and unit trailers after the wave rebase
    assert (repo / "README.md").read_text(encoding="utf-8") == "dopflow from main\ndopflow from TASK-2\n"
    subjects = _git(repo, "log", "HEAD~2..HEAD", "--format=%s").splitlines()
    assert set(subjects) == {"Implement TASK-1", "Implement TASK-2"}
    trailers = _git(repo, "log", "HEAD~2..HEAD", "--format=%(trailers:key=Dopflow,valueonly)").splitlines()
    assert any(t.startswith(f"TASK-1 | {unit_by_task['TASK-1']} |") for t in trailers), trailers
    assert any(t.startswith(f"TASK-2 | {unit_by_task['TASK-2']} |") for t in trailers), trailers
    assert not any(t.startswith(f"{wave_journal.run_id} |") for t in trailers), trailers


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_lane_resolve_review_finding_requires_committed_fix_and_lands(
    tmp_path: Path, wave_stub: _WaveStub
) -> None:
    repo = _repo(tmp_path)
    wave_stub.conflict_repo = repo
    wave_stub.reject_first_resolve = True
    wf = tmp_path / "dopflow.yaml"
    pol = tmp_path / "policy.yaml"
    tasks = tmp_path / "tasks.yaml"
    runs = tmp_path / "runs"
    _wave_workflow(wf)
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"},
                    {"id": "TASK-2", "title": "Second task", "status": "ready", "tier": "standard"},
                ]
            }
        ),
        encoding="utf-8",
    )

    cli = CliRunner()
    res = cli.invoke(
        app,
        [
            "run",
            str(wf),
            "--policy",
            str(pol),
            "--tasks",
            str(tasks),
            "--repo",
            str(repo),
            "--runs-dir",
            str(runs),
        ],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output

    journals = list_run_journals(runs)
    (wave_journal,) = [j for j in journals if j.reconstruct().wave_units is not None]
    unit_by_task = {j.reconstruct().only_task: j.run_id for j in journals if j.reconstruct().wave_units is None}
    wave_events = wave_journal.read_events()
    # rebase-check failed when the resolve-review fix was left uncommitted, then passed after amending
    assert any(isinstance(e, NodeFailedEvent) and e.node_id == "resolve/rebase-check" for e in wave_events)
    assert (repo / "README.md").read_text(encoding="utf-8") == "dopflow from main\ndopflow from TASK-2\n"
    subjects = _git(repo, "log", "HEAD~2..HEAD", "--format=%s").splitlines()
    assert set(subjects) == {"Implement TASK-1", "Implement TASK-2"}
    trailers = _git(repo, "log", "HEAD~2..HEAD", "--format=%(trailers:key=Dopflow,valueonly)").splitlines()
    assert any(t.startswith(f"TASK-1 | {unit_by_task['TASK-1']} |") for t in trailers), trailers
    assert any(t.startswith(f"TASK-2 | {unit_by_task['TASK-2']} |") for t in trailers), trailers


# ------------------------------------------------------------------ base-gate after a gated wave


def _wave_land_nodes(tmp_path: Path, *, base_moves: bool, commit: str = "") -> tuple[list[Any], list[Any]]:
    """Run a one-task wave of dopflow.yaml onto its integration branch; with `base_moves` the base
    gets a commit while `wave/gate` runs, before the integration branch is created from it, so the
    wave's rebase moves. `commit` replaces how the base commits: by default a new file. Returns the wave journal's events and the `when:` decisions for
    `land/base-gate`."""
    repo = _repo(tmp_path)
    wf, pol, tasks, runs = (tmp_path / n for n in ("dopflow.yaml", "policy.yaml", "tasks.yaml", "runs"))
    _wave_workflow(wf, land_branch=True)
    if base_moves:
        doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        base = shlex.quote(str(repo))
        commit = commit or f"echo moved > {base}/moved.txt && git -C {base} add moved.txt && git -C {base} commit -qm moved"
        _set_gate(
            doc,
            'sh check.sh && if [ "{{run.id}}" = "{{wave.id}}" ]; then '
            f"git -C {base} log -1 --format=%s | grep -qx moved || {{ {commit}; }}; fi",
        )
        wf.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump({"tasks": [{"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"}]}),
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--policy", str(pol), "--tasks", str(tasks), "--repo", str(repo), "--runs-dir", str(runs)],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    journal = next(j for j in list_run_journals(runs) if j.reconstruct().wave_units is not None)
    events = journal.read_events()
    decisions = [e for e in events if isinstance(e, WhenEvaluatedEvent) and e.node_id == "land/base-gate"]
    return events, decisions


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
@pytest.mark.parametrize("base_moves", [False, True], ids=["noop-rebase", "rebased"])
def test_dopflow_yaml_gates_the_base_only_for_a_tree_wave_gate_did_not_pass(
    tmp_path: Path, wave_stub: _WaveStub, base_moves: bool
) -> None:
    events, decisions = _wave_land_nodes(tmp_path, base_moves=base_moves)
    completed = [e.node_id for e in events if isinstance(e, NodeCompletedEvent)]
    assert "wave/gate" in completed
    assert [d.holds for d in decisions] == [base_moves]
    assert ("land/base-gate" in completed) is base_moves


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_dopflow_yaml_base_gate_follows_the_tree_and_not_whether_the_rebase_moved(
    tmp_path: Path, wave_stub: _WaveStub
) -> None:
    base = shlex.quote(str(tmp_path / "repo"))
    events, decisions = _wave_land_nodes(
        tmp_path, base_moves=True, commit=f"git -C {base} commit -q --allow-empty -m moved"
    )
    outputs = {e.node_id: e.outputs for e in events if isinstance(e, NodeCompletedEvent)}
    assert outputs["land/rebase"] == {"rebase.moved": True}
    assert [d.holds for d in decisions] == [False]
    assert "land/base-gate" not in outputs


def _module_cmd(name: str, **values: str) -> str:
    """The command of dopflow.yaml's module `name`, its placeholders filled with `values`."""
    cmd = yaml.safe_load((REPO / "dopflow.yaml").read_text(encoding="utf-8"))["modules"][name]["cmd"]
    for key, value in values.items():
        cmd = cmd.replace("{{" + key.replace("_", ".") + "}}", shlex.quote(value))
    assert "{{" not in cmd
    return cmd


def _output(cmd: str, cwd: Path) -> dict[str, Any]:
    done = subprocess.run(["sh", "-c", cmd], cwd=cwd, check=True, capture_output=True, text=True, timeout=60)
    return json.loads(done.stdout.split("```json\n")[1].split("\n```")[0])


def _wave_gate(repo: Path, check: str) -> subprocess.CompletedProcess[str]:
    """dopflow.yaml's `wave-gate` command in `repo`, with `check` in place of its checks."""
    cmd = _module_cmd("wave-gate")
    assert "sh scripts/gate.sh" in cmd
    cmd = cmd.replace("sh scripts/gate.sh", f"sh -c {shlex.quote(check)}")
    return subprocess.run(["sh", "-c", cmd], check=False, cwd=repo, capture_output=True, text=True, timeout=60)


def _gate_tree(repo: Path, check: str = "true") -> str:
    done = _wave_gate(repo, check)
    assert done.returncode == 0, done.stderr
    return str(json.loads(done.stdout.split("```json\n")[1].split("\n```")[0])["gate.tree"])


def test_an_empty_gate_tree_makes_base_gate_due(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tree = _gate_tree(repo)
    due = _module_cmd("base-tree", wave_id="w", run_id="w", base_dir=str(repo), gate_tree="")
    assert _output(due, repo) == {"gate.base_due": True}
    same = _module_cmd("base-tree", wave_id="w", run_id="w", base_dir=str(repo), gate_tree=tree)
    assert tree == _git(repo, "rev-parse", "HEAD^{tree}").strip()
    assert _output(same, repo) == {"gate.base_due": False}


@pytest.mark.parametrize(
    "check",
    [
        "echo x > new && git add new && git commit -qm late",
        "echo x > new",
        "echo x >> README.md",
    ],
    ids=["commit", "untracked", "uncommitted"],
)
def test_wave_gate_records_no_tree_for_a_lane_that_changes_while_it_runs(tmp_path: Path, check: str) -> None:
    assert _gate_tree(_repo(tmp_path), check) == ""


@pytest.mark.parametrize("check", ["true", "rm new", "git add new && git commit -qm late"])
def test_wave_gate_records_no_tree_for_a_lane_that_is_dirty_when_it_starts(tmp_path: Path, check: str) -> None:
    repo = _repo(tmp_path)
    (repo / "new").write_text("x", encoding="utf-8")
    assert _gate_tree(repo, check) == ""


def test_a_red_wave_gate_keeps_its_exit_code_and_records_no_tree(tmp_path: Path) -> None:
    done = _wave_gate(_repo(tmp_path), "exit 7")
    assert done.returncode == 7
    assert "gate.tree" not in done.stdout


def _broken_wave(tmp_path: Path, gate: str) -> list[str]:
    """A one-task wave of dopflow.yaml whose gates run `gate` and whose base gate fails on
    broken.txt; returns the arguments of `dop run` and `dop resume`."""
    repo = _repo(tmp_path)
    wf, pol, tasks, runs = (tmp_path / n for n in ("dopflow.yaml", "policy.yaml", "tasks.yaml", "runs"))
    _wave_workflow(wf, land_branch=True)
    doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
    _set_gate(doc, gate)
    doc["modules"]["base-gate"]["cmd"] = "cd {{base.dir}} && test ! -e broken.txt"
    wf.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump({"tasks": [{"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"}]}),
        encoding="utf-8",
    )
    return [str(wf), "--policy", str(pol), "--tasks", str(tasks), "--repo", str(repo), "--runs-dir", str(runs)]


def _wave_journal(tmp_path: Path) -> Any:
    return next(j for j in list_run_journals(tmp_path / "runs") if j.reconstruct().wave_units is not None)


def _base_gate_decisions(tmp_path: Path) -> list[bool]:
    events = _wave_journal(tmp_path).read_events()
    return [e.holds for e in events if isinstance(e, WhenEvaluatedEvent) and e.node_id == "land/base-gate"]


_LATE_COMMIT = "echo x > broken.txt && git add broken.txt && git commit -qm late"


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_dopflow_yaml_gates_the_base_after_a_commit_during_the_wave_gate(
    tmp_path: Path, wave_stub: _WaveStub
) -> None:
    gate = f'test ! -e broken.txt || exit 1; if [ "{{{{run.id}}}}" = "{{{{wave.id}}}}" ]; then {_LATE_COMMIT}; fi'
    args = _broken_wave(tmp_path, gate)

    result = CliRunner().invoke(app, ["run", *args])

    assert result.exit_code != 0, result.output
    assert _base_gate_decisions(tmp_path)[:1] == [True]


class _Stopped(BaseException):
    """The process dies."""


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_dopflow_yaml_gates_the_base_after_a_commit_between_the_wave_gate_and_the_resume(
    tmp_path: Path, wave_stub: _WaveStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _broken_wave(tmp_path, "test ! -e broken.txt")
    append = EventJournal.append

    def stop_after_wave_gate(self: EventJournal, event: Any) -> Any:
        written = append(self, event)
        if isinstance(event, NodeCompletedEvent) and event.node_id == "wave/gate":
            raise _Stopped
        return written

    with monkeypatch.context() as patch:
        patch.setattr(EventJournal, "append", stop_after_wave_gate)
        with pytest.raises(_Stopped):
            CliRunner().invoke(app, ["run", *args], catch_exceptions=False)
    (tmp_path / "runs" / "scheduler.json").unlink()  # it names this process, which is alive
    listed = _git(tmp_path / "repo", "worktree", "list", "--porcelain").splitlines()
    lane = next(Path(ln.split()[1]) for ln in listed if ln.startswith("worktree ") and "wave-" in ln)
    _git(lane, "commit", "--allow-empty", "-qm", "before")
    (lane / "broken.txt").write_text("x\n", encoding="utf-8")
    _git(lane, "add", "broken.txt")
    _git(lane, "commit", "-qm", "late")

    result = CliRunner().invoke(app, ["resume", *args])

    assert result.exit_code != 0, result.output
    assert _base_gate_decisions(tmp_path)[:1] == [True]


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
@pytest.mark.parametrize(
    ("committed", "base_moves", "due"),
    [(True, False, False), (True, True, True), (False, False, True)],
    ids=["committed", "committed-and-rebased", "uncommitted"],
)
def test_dopflow_yaml_gates_the_base_by_the_tree_a_repaired_wave_gate_passed_on(
    tmp_path: Path, wave_stub: _WaveStub, committed: bool, base_moves: bool, due: bool
) -> None:
    repo = _repo(tmp_path)
    wf, pol, tasks, runs = (tmp_path / n for n in ("dopflow.yaml", "policy.yaml", "tasks.yaml", "runs"))
    _wave_workflow(wf, land_branch=True)
    doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
    move = ""
    if base_moves:
        base = shlex.quote(str(repo))
        commit = f"echo moved > {base}/moved.txt && git -C {base} add moved.txt && git -C {base} commit -qm moved"
        move = f" && {{ git -C {base} log -1 --format=%s | grep -qx moved || {{ {commit}; }}; }}"
    _set_gate(doc, f'if [ "{{{{run.id}}}}" = "{{{{wave.id}}}}" ]; then test -e fix.txt{move}; fi')
    wf.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _policy(pol)
    tasks.write_text(
        yaml.safe_dump({"tasks": [{"id": "TASK-1", "title": "First task", "status": "ready", "tier": "standard"}]}),
        encoding="utf-8",
    )
    args = [str(wf), "--policy", str(pol), "--tasks", str(tasks), "--repo", str(repo), "--runs-dir", str(runs)]
    first = CliRunner().invoke(app, ["run", *args])
    assert first.exit_code != 0, first.output
    journal = next(j for j in list_run_journals(runs) if j.reconstruct().wave_units is not None)
    listed = _git(repo, "worktree", "list", "--porcelain").splitlines()
    lane = next(Path(ln.split()[1]) for ln in listed if ln.startswith("worktree ") and "wave-" in ln)
    (lane / "fix.txt").write_text("x\n", encoding="utf-8")
    if committed:
        _git(lane, "add", "fix.txt")
        _git(lane, "commit", "-qm", "fix")

    result = CliRunner().invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    events = journal.read_events()
    decisions = [e for e in events if isinstance(e, WhenEvaluatedEvent) and e.node_id == "land/base-gate"]
    assert [d.holds for d in decisions] == [due]
    assert ("land/base-gate" in [e.node_id for e in events if isinstance(e, NodeCompletedEvent)]) is due
