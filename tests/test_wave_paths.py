"""Paths a wave rarely takes, exercised on purpose through the CLI: the repo's own `dopflow.yaml`
flows run on a scratch git repo and board with a stub runner, without network.

One scheduler (`dop run`) works through two Ready tasks whose paths overlap:

- T-1 starts; its implement session changes `value.txt`, edits the workflow file while the
  scheduler runs and moves T-2 (`dop move`), so T-2's run starts after the edit and journals the
  drift warning, which `dop status` shows with the restart hint.
- T-2 lands a check that T-1's change breaks. T-1's rebase onto the moved base is clean, its
  `land/gate` fails, and the `repair-lane` flow repairs the lane.
- The repair's review routes to an account whose quota the stub reports over its stop threshold;
  `policy.wait_for_reset_up_to_min` is 0, so T-1's run parks (interrupted) and the scheduler stops.
- Once the quota reads under the threshold again, `dop resume` continues T-1 at that review; T-1
  lands, and `dop report` shows the cost the test policy's prices estimate for the stub's tokens.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunStartedEvent,
    WorkflowChangedEvent,
    list_run_journals,
)
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult, TokenUsage
from dopflow.testing import FakeRunnerAdapter

ROOT = Path(__file__).resolve().parents[1]
IMPL_MODEL = "stub-impl"
PRICE = {"input": 2.0, "output": 8.0, "cache_read": 0.5}
USAGE = TokenUsage(input=1000, output=200, cache_read=4000)
ESTIMATE = round((1000 * 2.0 + 200 * 8.0 + 4000 * 0.5) / 1_000_000, 6)
CHECK = "checks/value.sh"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(cwd: Path, path: str, text: str, message: str) -> None:
    (cwd / path).parent.mkdir(parents=True, exist_ok=True)
    (cwd / path).write_text(text, encoding="utf-8")
    _git(cwd, "add", path)
    _git(cwd, "commit", "-qm", message)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / ".gitignore").write_text(".dopflow/\n", encoding="utf-8")
    (repo / "value.txt").write_text("1\n", encoding="utf-8")
    # the scratch gate: every check under checks/ passes
    (repo / "run-checks.sh").write_text(
        'for f in checks/*.sh; do [ -e "$f" ] || continue; sh "$f" || exit 1; done\n', encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _workflow(path: Path) -> None:
    """The repo's `dopflow.yaml` with its flows as they are; the exec modules that run this repo's
    toolchain run the scratch checks, the commits commit what the lane holds, the board is a
    tasks.yaml and each agent prompt names its module, which the stub reads."""
    doc = yaml.safe_load((ROOT / "dopflow.yaml").read_text(encoding="utf-8"))
    doc["entry"] = "build"
    doc["tasks"] = {**doc["tasks"], "provider": "yaml", "options": {}}
    doc["intake"].pop("labels")  # the test boards hold one project's tasks
    doc["scheduler"] = {**doc.get("scheduler", {}), "concurrency": 3}
    # without a wave it lands on the base checkout: no integration branch, no pull requests
    doc["scheduler"].pop("land_branch", None)
    doc["flows"]["land"] = [
        s for s in doc["flows"]["land"] if s.get("use") not in ("wave-pr-draft", "ci-wait", "wave-pr-ready", "close-prs")
    ]
    modules = doc["modules"]
    for name, mod in modules.items():
        if mod["type"] == "agent":
            mod["prompt"] = f"{name} {{{{task.id}}}}"
    modules["gate"]["cmd"] = "sh run-checks.sh"
    modules["base-gate"] = {
        "type": "exec",
        "access": "base-write",
        "lock": "base",
        "cmd": "cd {{base.dir}} && sh run-checks.sh",
    }
    doc["flows"]["land"].append(
        {
            "use": "base-gate",
            "on_fail": {"call": "repair-base", "then": "base-clean", "max": 2, "park": True},
        }
    )
    commit = "git add -A && { git diff --cached --quiet || git commit -qm {{commit.message}}; }"
    modules["commit-with-message"]["cmd"] = commit
    modules["land-commit"]["cmd"] = commit
    modules["commit"]["cmd"] = "git add -A && { git diff --cached --quiet || git commit -qm {{task.id}}; }"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _policy(path: Path) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "accounts": {
                    "impl": {
                        "harness": "stub",
                        "quota_bucket": "impl",
                        "models": {"task": IMPL_MODEL},
                        "prices": {IMPL_MODEL: PRICE},
                    },
                    "reviewer": {"harness": "stub", "quota_bucket": "review", "models": {"review": "stub-review"}},
                },
                "routes": {
                    "task:standard": ["impl"],
                    "task:mechanical": ["impl"],
                    "review": ["reviewer"],
                },
                "policy": {"wait_for_reset_up_to_min": 0},
            }
        ),
        encoding="utf-8",
    )


def _tasks(path: Path) -> None:
    # both tasks touch checks/: the path rule holds T-2 back until T-1 moves it
    tasks = [
        {"id": "T-1", "title": "value two", "status": "ready", "tier": "standard", "paths": ["value.txt", "checks/"]},
        {"id": "T-2", "title": "value check", "status": "ready", "tier": "standard", "paths": ["checks/"]},
    ]
    path.write_text(yaml.safe_dump({"tasks": tasks}), encoding="utf-8")


class Stub:
    """The stub runner: acts per module (the first word of its prompt) in the session's lane and
    reports tokens without a dollar cost. `over` puts the `review` quota bucket over its stop
    threshold."""

    def __init__(self, tmp_path: Path, repo: Path) -> None:
        self.tmp = tmp_path
        self.repo = repo
        self.over = False
        self.sessions: list[str] = []

    async def __call__(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        module, task = req.prompt.split()[:2]
        self.sessions.append(f"{module} {task}")
        outputs: dict[str, Any] = {}
        cwd = req.cwd
        if module == "implement" and task == "T-1":
            _commit(cwd, "value.txt", "2\n", "value two")
            # the workflow file changes under the running scheduler, then T-2 starts beside T-1
            wf = self.tmp / "dopflow.yaml"
            wf.write_text(wf.read_text(encoding="utf-8") + "# edited while the scheduler runs\n", encoding="utf-8")
            self._dop("move", "T-2")
            await self._until_landed()
        elif module == "implement" and task == "T-2":
            _commit(cwd, CHECK, 'test "$(cat value.txt)" = 1\n', "check the value")
        elif module == "lane-repair":
            _commit(cwd, CHECK, 'test "$(cat value.txt)" = 2\n', "check the new value")
            self.over = True  # the repair used up the review account's quota
        elif module == "review":
            outputs = {"review.findings": [], "review.criteria": []}
        elif module == "lane-repair-review":
            outputs = {"lane-repair.findings": []}
        elif module == "repair-review":
            outputs = {"repair.findings": []}
        elif module == "security-review":
            outputs = {"security.findings": []}
        elif module in ("commit-message", "land-commit-message"):
            outputs = {"commit.message": f"{task} change"}
        out_dir = req.env.get("DOP_OUTPUT_DIR")
        for key, value in outputs.items():
            assert out_dir, f"{module} declares outputs but has no DOP_OUTPUT_DIR"
            (Path(out_dir) / f"{key}.json").write_text(json.dumps(value), encoding="utf-8")
        return SessionResult(ok=True, session_id=f"s-{module}-{task}-{len(self.sessions)}", text="done", usage=USAGE,
                             tokens=USAGE.input + USAGE.output, model=req.model)

    def usage(self, bucket: str | None) -> RateWindow | None:
        if bucket == "review" and self.over:
            return RateWindow(five_hour_util=0.99, five_hour_resets_at=int(time.time()) + 3600)
        return RateWindow(five_hour_util=0.1, five_hour_resets_at=int(time.time()) + 3600)

    def _dop(self, *args: str) -> None:
        cmd = [sys.executable, "-m", "dopflow", *args, "--workflow", str(self.tmp / "dopflow.yaml"),
               "--tasks", str(self.tmp / "tasks.yaml"), "--repo", str(self.repo), "--runs-dir", str(self.tmp / "runs")]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stdout + res.stderr

    async def _until_landed(self) -> None:
        """Waits until T-2's check is on the base."""
        for _ in range(600):
            if (self.repo / CHECK).is_file():
                return
            await asyncio.sleep(0.1)
        raise AssertionError("T-2 did not land")


class StubAdapter(FakeRunnerAdapter):
    def __init__(self, stub: Stub) -> None:
        super().__init__("stub", stub)
        self.stub = stub

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return self.stub.usage(bucket)


@pytest.fixture
def stub(tmp_path: Path) -> Iterator[Stub]:
    s = Stub(tmp_path, _repo(tmp_path))
    adapter = StubAdapter(s)
    register_harness("stub", lambda **_: adapter)
    try:
        yield s
    finally:
        unregister_harness("stub")


def _events(journal: EventJournal) -> list[Any]:
    return journal.read_events()


def _run_of(runs: Path, task: str) -> EventJournal:
    (journal,) = [j for j in list_run_journals(runs) if j.reconstruct().only_task == task]
    return journal


def test_one_scheduler_takes_the_drift_warning_the_lane_repair_the_quota_park_and_a_price(
    tmp_path: Path, stub: Stub
) -> None:
    repo = stub.repo
    wf, pol, tasks, runs = tmp_path / "dopflow.yaml", tmp_path / "policy.yaml", tmp_path / "tasks.yaml", tmp_path / "runs"
    _workflow(wf)
    _policy(pol)
    _tasks(tasks)
    common = ["--policy", str(pol), "--tasks", str(tasks), "--repo", str(repo), "--runs-dir", str(runs)]
    cli = CliRunner()

    res = cli.invoke(app, ["run", str(wf), *common], env={"COLUMNS": "300"})
    assert res.exit_code == 1, res.output  # a unit parked on quota: not every unit ended ok
    assert "T-2: completed" in res.output and "T-1: parked on quota" in res.output

    # ---- the drift warning: T-2's run started after the edit, T-1's before it
    t1, t2 = _run_of(runs, "T-1"), _run_of(runs, "T-2")
    assert not any(isinstance(e, WorkflowChangedEvent) for e in _events(t1))
    (changed,) = [e for e in _events(t2) if isinstance(e, WorkflowChangedEvent)]
    started = next(e for e in _events(t2) if isinstance(e, RunStartedEvent))
    assert started.workflow_file is not None and changed.parsed_sha256 == started.workflow_file.sha256
    assert changed.file_sha256 != changed.parsed_sha256
    status = cli.invoke(app, ["status", "--runs-dir", str(runs)], env={"COLUMNS": "300"})
    assert status.exit_code == 0, status.output
    out = " ".join(status.output.split())
    assert f"Run: {t2.run_id}" in out
    assert "Warning:" in out and "restart the scheduler" in out and changed.parsed_sha256[:12] in out

    def _task_status(tid: str) -> str:
        items = yaml.safe_load(tasks.read_text(encoding="utf-8"))["tasks"]
        return next(t["status"] for t in items if t["id"] == tid)

    # ---- T-2 landed its check
    assert t2.reconstruct().status == "completed"
    assert _task_status("T-2") == "done"

    # ---- T-1: a clean rebase, land/gate failed, the repair-lane flow ran, the review parked the run
    state = t1.reconstruct()
    assert state.status == "interrupted"
    events = _events(t1)
    nodes = [e.node_id for e in events if isinstance(e, NodeStartedEvent)]
    assert "land/rebase" in nodes and "land/resolve-conflicts" not in " ".join(nodes)
    assert any(isinstance(e, NodeFailedEvent) and e.node_id == "land/gate" for e in events)
    assert any(n.endswith("lane-repair") for n in nodes)
    assert any(isinstance(e, NodeCompletedEvent) and e.node_id.endswith("repair-lane/gate") for e in events), nodes
    (wait,) = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert wait.node_id.endswith("lane-repair-review")
    assert "reviewer" in wait.reason and "> limit 0s" in wait.reason
    assert "parked on quota" in res.output and "reviewer" in res.output
    assert _task_status("T-1") == "in_progress"
    assert _git(repo, "show", "HEAD:value.txt") == "1"

    # ---- the quota reads under its threshold again: dop resume continues T-1 at the review
    stub.over = False
    before = len(stub.sessions)
    res = cli.invoke(app, ["resume", str(wf), *common], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    assert stub.sessions[before] == "lane-repair-review T-1"
    assert "lane-repair T-1" not in stub.sessions[before:]
    state = t1.reconstruct()
    assert state.status == "completed" and state.resumes == 1, state.error
    assert _task_status("T-1") == "done"
    assert _git(repo, "show", "HEAD:value.txt") == "2"
    assert _git(repo, "show", f"HEAD:{CHECK}") == 'test "$(cat value.txt)" = 2'
    assert _git(repo, "status", "--porcelain") == ""

    # ---- the cost estimate from the test policy's price: implement ran on the priced model
    report = cli.invoke(app, ["report", t1.run_id, "--runs-dir", str(runs), "--repo", str(repo), "--json"])
    assert report.exit_code == 0, report.output
    cost = json.loads(report.output)["tasks"][0]["cost_usd"]
    assert cost["estimated"]["build/implement"] == ESTIMATE
    assert "build/review" in cost["unknown"]
    text = cli.invoke(app, ["report", t1.run_id, "--runs-dir", str(runs), "--repo", str(repo)], env={"COLUMNS": "300"})
    assert f"build/implement: ~${ESTIMATE:.4f} est." in text.output
