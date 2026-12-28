"""One dop process of a test of the slots the processes of a machine share: a scheduler over its own
repository, whose sessions and `exec` nodes run until the test lets them go.

Run as `python slot_process.py <spec>`, `spec` a JSON object: `root` (the directory the processes of a
test share), `label` (this process), `tasks` (ids, each in a lane of its own), and `max_concurrent`
of the account `acct` or `locks` of the policy. With `lock`, the workflow is one `exec` node holding
it; else one agent node.

A node marks itself as running under `root/running`, notes how many run at once in `root/peaks`
and ends once `root/go-<label>` exists."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from dopflow.engine import ExecResult, StepEngine
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

GIVE_UP_S = 90.0


async def occupy(root: Path, label: str, task_id: str) -> None:
    mark = root / "running" / f"{label}-{task_id}"
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.touch()
    with (root / "peaks").open("a", encoding="utf-8") as peaks:
        peaks.write(f"{len(list(mark.parent.iterdir()))}\n")
    try:
        async with asyncio.timeout(GIVE_UP_S):
            while not (root / f"go-{label}").exists():
                await asyncio.sleep(0.01)
    finally:
        mark.unlink()


class Harness:
    name = "claude"
    supports_subagents = False

    def __init__(self, root: Path, label: str) -> None:
        self.root, self.label = root, label

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        await occupy(self.root, self.label, req.env["DOP_TASK_ID"])
        return SessionResult(ok=True, session_id=f"s-{req.env['DOP_TASK_ID']}", text="done")

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def main(spec: dict[str, Any]) -> int:
    root, label, lock = Path(spec["root"]), spec["label"], spec.get("lock")
    tasks = FakeTaskProvider([{"id": t, "title": t, "status": "ready"} for t in spec["tasks"]])
    node = (
        {"type": "exec", "cmd": "work", "lock": lock}
        if lock
        else {"type": "agent", "requires": "llm(task)", "prompt": "Work on {{task.id}}"}
    )
    workflow = WorkflowSpec.model_validate(
        {
            "name": "slot-demo",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "scheduler": {"concurrency": len(spec["tasks"])},
            "modules": {"work": node},
            "flows": {"build": [{"use": "work"}]},
        }
    )
    account: dict[str, Any] = {"harness": "claude", "models": {"session": "opus"}}
    if spec.get("max_concurrent") is not None:
        account["max_concurrent"] = spec["max_concurrent"]
    policy = PolicySpec.model_validate(
        {"accounts": {"acct": account}, "routes": {"task": ["acct"]}, "locks": spec.get("locks", {})}
    )

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        await occupy(root, label, env["DOP_TASK_ID"])
        return ExecResult(0)

    harness = Harness(root, label)
    engine = StepEngine(
        workflow,
        runs_dir=root / label / "runs",
        router=PolicyRouter(policy, adapter_of=lambda name: None),  # no live usage read
        tasks=tasks,
        workspace=FakeWorkspaceProvider(root / label / "lanes", shared=False),
        harness_factory=lambda name: harness,
        exec_runner=exec_runner,
    )
    return 0 if asyncio.run(Scheduler(engine, tasks=tasks).run()).ok else 1


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))
