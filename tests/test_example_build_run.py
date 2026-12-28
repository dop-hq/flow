"""The build example runs end to end on a git repository: its unit pool walks the reviewed task
flow, and what a session adds or edits reaches the base."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.plugins import build_workspace_provider
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.schema import load_workflow
from dopflow.testing import FakeRunnerAdapter, FakeTaskProvider

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "build.yaml"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    (repo / "app.py").write_text("old\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


async def _session(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
    step = req.name.rsplit("-", 1)[0]
    payload: dict[str, object] = {}
    if step == "implementer":
        (req.cwd / "app.py").write_text("import added\n", encoding="utf-8")
        (req.cwd / "added.py").write_text("new\n", encoding="utf-8")
        payload = {"implementer.manifest": "done"}
    elif step in {"task-reviewer", "review-defect", "integration-review"}:
        payload = {"review.findings": []}
    elif step == "fix-triage":
        payload = {"fix.tasks": []}
    return SessionResult(ok=True, session_id=f"s-{req.name}", text=f"```json\n{json.dumps(payload)}\n```")


async def _exec(cmd: str, cwd: Path, env: dict[str, str], **kwargs: object) -> ExecResult:
    """The project's own commands (`make`, `./scripts/`) and the push are faked; git runs."""
    if cmd.startswith(("make ", "./scripts/", "git push")):
        out = json.dumps({"verify.has_new_reds": False}) if "scripts/verify" in cmd else "{}"
        if "review-tests" in cmd:
            out = json.dumps({"review.findings": []})
        return ExecResult(0, stdout=out)
    return await default_exec_runner(cmd, cwd, env, **kwargs)  # type: ignore[arg-type]


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_the_build_example_lands_a_new_and_an_edited_file_on_the_base(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    items = [{"id": "T-1", "title": "add a module", "status": "ready", "tier": "standard"}]
    (tmp_path / "tasks.yaml").write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    harness = FakeRunnerAdapter("claude", handler=_session)
    engine = StepEngine(
        load_workflow(EXAMPLE),
        workflow_dir=EXAMPLE.parent,
        runs_dir=tmp_path / "runs",
        tasks=FakeTaskProvider(items),
        workspace=build_workspace_provider(repo),
        harness_factory=lambda name: harness,
        exec_runner=_exec,
        installed_harnesses=["claude"],
    )

    outcome = asyncio.run(engine.run_wave())

    assert outcome.ok and outcome.landed, outcome.error
    assert _git(repo, "show", "main:added.py") == "new"
    assert _git(repo, "show", "main:app.py") == "import added"
    steps = [r.name.rsplit("-", 1)[0] for r in harness.calls]
    assert steps[:3] == ["implementer", "task-reviewer", "review-defect"]
