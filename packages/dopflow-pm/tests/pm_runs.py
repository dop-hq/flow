"""Real runs for the PM tests: a git project with a yaml board, executed by the engine with a
fake harness, so every journal, report and notifier event is the one dopflow writes."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.protocols import EventCallback, Notifier, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, load_workflow
from dopflow.testing import FakeRunnerAdapter, FakeTaskProvider, FakeWorkspaceProvider

PARK_REASON = "the spec names two formats; which one?"

POLICY = {
    "accounts": {"acct": {"harness": "claude", "models": {"task": "opus", "review": "opus"}}},
    "routes": {"task": ["acct"], "review": ["acct"]},
    "policy": {"wait_for_reset_up_to_min": 20},
}


@dataclass
class Project:
    """A repository with `workflow.yaml` and `tasks.yaml`, and the runs directory of its runs."""

    repo: Path
    runs_dir: Path
    workflow: Path

    def journal(self, run_id: str) -> list[dict[str, Any]]:
        text = (self.runs_dir / run_id / "events.jsonl").read_text(encoding="utf-8")
        return [json.loads(line) for line in text.split("\n") if line]


def make_project(tmp_path: Path, workflow: dict[str, Any], *task_ids: str) -> Project:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "workflow.yaml").write_text(yaml.safe_dump(workflow, sort_keys=False), encoding="utf-8")
    items = [{"id": t, "title": f"Title of {t}", "status": "ready"} for t in task_ids]
    (repo / "tasks.yaml").write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    (repo / ".gitignore").write_text(".dopflow/\n", encoding="utf-8")
    for argv in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "t"],
        ["config", "user.email", "t@example.invalid"],
        ["add", "-A"],
        ["commit", "-q", "-m", "init"],
    ):
        subprocess.run(["git", *argv], cwd=repo, check=True, capture_output=True)
    return Project(repo=repo, runs_dir=repo / ".dopflow" / "runs", workflow=repo / "workflow.yaml")


class Harness(FakeRunnerAdapter):
    """Fake sessions: a task in `fail` fails, a task in `limited` hits its account limit."""

    def __init__(self, *, fail: set[str] | None = None, limited: set[str] | None = None) -> None:
        super().__init__("claude", handler=self._session)
        self.fail = fail or set()
        self.limited = limited or set()
        self.router: PolicyRouter | None = None

    async def _session(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        task = req.env["DOP_TASK_ID"]
        if task in self.limited and self.router is not None:
            self.router.report_limit("acct", resets_at=int(time.time()) + 36_000)
            return SessionResult(ok=False, end_kind="limit", error="usage limit reached")
        if task in self.fail:
            return SessionResult(ok=False, end_kind="error", error=f"implementing {task} failed")
        return SessionResult(ok=True, session_id=f"s-{task}", text="done")


def engine(
    project: Project,
    *,
    harness: Harness | None = None,
    notifiers: list[Notifier] | None = None,
    exec_runner: Callable[..., Any] | None = None,
) -> StepEngine:
    wf = load_workflow(project.workflow)
    router = PolicyRouter(PolicySpec.model_validate(POLICY))
    harness = harness or Harness()
    harness.router = router
    items = yaml.safe_load((project.repo / "tasks.yaml").read_text(encoding="utf-8"))["tasks"]
    return StepEngine(
        wf,
        runs_dir=project.runs_dir,
        router=router,
        tasks=FakeTaskProvider(items),
        workspace=FakeWorkspaceProvider(project.repo.parent / "lanes", shared=False),
        harness_factory=lambda name: harness,
        exec_runner=exec_runner or default_exec_runner,
        workflow_dir=project.repo,
        workflow_path=project.workflow,
        notifiers=notifiers,
    )


def run_task(project: Project, task_id: str, **kwargs: Any) -> Any:
    return asyncio.run(engine(project, **kwargs).run(only_task=task_id))


def run_wave(project: Project, **kwargs: Any) -> Any:
    return asyncio.run(engine(project, **kwargs).run_wave())


# ------------------------------------------------------------------ workflows


def gate_workflow(command: str, **module: Any) -> dict[str, Any]:
    """One exec step per task."""
    return {
        "name": "pm-gate",
        "tasks": {"provider": "yaml"},
        "modules": {"gate": {"type": "exec", "cmd": command, **module}},
        "flows": {"build": [{"use": "gate"}]},
    }


def agent_workflow() -> dict[str, Any]:
    return {
        "name": "pm-agent",
        "tasks": {"provider": "yaml"},
        "modules": {"impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}"}},
        "flows": {"build": [{"use": "impl"}]},
    }


def wave_workflow(**build: Any) -> dict[str, Any]:
    """A wave whose units run `impl` (an agent) and `check` (an exec that may park its task)."""
    return {
        "name": "pm-wave",
        "entry": "build",
        "tasks": {
            "provider": "yaml",
            "transitions": {"failure": {"to": "blocked"}, "parked": {"to": "blocked"}},
        },
        "modules": {
            "impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}"},
            "check": {"type": "exec", "cmd": "check {{task.id}}", "outputs": ["task.park"]},
            "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "true"},
        },
        "flows": {
            "build": [{"id": "lanes", "type": "pool", "concurrency": 1, "items": "wave.units", "run": "unit"}],
            "unit": [{"use": "impl"}, {"use": "check"}],
            "land": [{"use": "merge"}],
        },
        "scheduler": {"land": "land"},
        **build,
    }


def parking_exec(*parked: str) -> Callable[..., Any]:
    """An exec runner whose `check` delivers `task.park` for the tasks in `parked`."""

    async def runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        task = cmd.removeprefix("check ").strip("'")
        if cmd.startswith("check ") and task in parked:
            park = {"task.park": {"reason": PARK_REASON, "kind": "needs_input"}}
            return ExecResult(0, stdout=f"```json\n{json.dumps(park)}\n```")
        return ExecResult(0)

    return runner
