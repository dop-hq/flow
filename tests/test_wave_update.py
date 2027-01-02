"""A running wave keeps the policy and the prompt files it started with until `dop wave update`
takes their new state, without disturbing running sessions."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_wave import Execs, _data, _engine, _events
from test_wave_commands import GatedHarness, _invoke, _tasks, _wf_file
from waits import BOUND_S

from dopflow.engine import StepEngine
from dopflow.journal import WaveUpdatedEvent
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import RouteOverride, StopAtOverride, WorkflowSpec, load_policy

pytestmark = [pytest.mark.order_free, pytest.mark.usefixtures("pool_order")]


class Prompts(GatedHarness):
    """Keeps the prompt each task's session was sent."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: dict[str, str] = {}

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        self.sent[req.env["DOP_TASK_ID"]] = req.prompt
        return await super().run(req, on_event=on_event)


def _policy_data(**accounts: dict[str, Any]) -> dict[str, Any]:
    base = {"harness": "claude", "max_concurrent": 5, "models": {"task": "opus"}}
    return {
        "accounts": {"acct": {**base, "stop_at": {"five_hour": 0.75}}} | accounts,
        "routes": {"task": ["acct"]},
    }


def _write_policy(path: Path, data: dict[str, Any]) -> None:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _setup(
    tmp_path: Path, *, override: RouteOverride | None = None, template: str = "impl.md"
) -> tuple[StepEngine, Prompts, Path, Path]:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    data["flows"]["build"][1]["order"] = "board"
    data["modules"]["impl"]["prompt"] = template
    wf_path = _wf_file(tmp_path, data)
    prompt = tmp_path / "impl.md"
    prompt.write_text("old {{task.id}}", encoding="utf-8")
    policy_path = tmp_path / "policy.yaml"
    _write_policy(policy_path, _policy_data())
    harness = Prompts()
    router = PolicyRouter(load_policy(policy_path), route_override=override)
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    eng = _engine(WorkflowSpec.model_validate(data), tmp_path, tasks, harness, Execs(), router=router)
    eng.workflow_path = wf_path
    eng.workflow_source = wf_path.read_bytes()
    eng.workflow_dir = tmp_path
    eng.policy_path = policy_path
    eng.policy_source = policy_path.read_bytes()
    eng.wave_poll_s = 0.05
    return eng, harness, policy_path, prompt


def _during_first_task(eng: StepEngine, harness: Prompts, act: Any) -> tuple[Any, Any]:
    """Run the wave, call `act` while T-1's session is open, then let it end."""
    started, release = harness.gate("T-1")

    async def run() -> tuple[Any, Any]:
        wave = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(started.wait(), timeout=BOUND_S)
        # in a thread: the command waits for the wave, which runs on this loop
        result = await asyncio.to_thread(act)
        release.set()
        return await asyncio.wait_for(wave, timeout=BOUND_S), result

    return asyncio.run(run())


def _update(eng: StepEngine, *flags: str) -> Any:
    return _invoke("wave", "update", *flags, "--runs-dir", str(eng.runs_dir))


def test_a_wave_sends_the_prompt_it_started_with(tmp_path: Path) -> None:
    eng, harness, _, prompt = _setup(tmp_path)

    outcome, _ = _during_first_task(eng, harness, lambda: prompt.write_text("new {{task.id}}", encoding="utf-8"))

    assert outcome.ok, outcome.error
    assert harness.sent == {"T-1": "old T-1", "T-2": "old T-2"}


def test_a_wave_keeps_a_prompt_file_that_is_removed(tmp_path: Path) -> None:
    eng, harness, _, prompt = _setup(tmp_path)

    outcome, _ = _during_first_task(eng, harness, prompt.unlink)

    assert outcome.ok, outcome.error
    assert harness.sent["T-2"] == "old T-2"


def test_a_wave_keeps_the_files_a_templated_prompt_can_name(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "T-2.md").write_text("old two", encoding="utf-8")
    (tmp_path / "prompts" / "T-1.md").write_text("old one", encoding="utf-8")
    eng, harness, _, _ = _setup(tmp_path, template="prompts/{{task.id}}.md")

    def edit() -> None:
        (tmp_path / "prompts" / "T-2.md").write_text("new two", encoding="utf-8")

    outcome, _ = _during_first_task(eng, harness, edit)

    assert outcome.ok, outcome.error
    assert harness.sent["T-2"] == "old two"


def test_update_prompts_takes_the_new_text_for_later_steps(tmp_path: Path) -> None:
    eng, harness, _, prompt = _setup(tmp_path)

    def act() -> Any:
        prompt.write_text("new {{task.id}}", encoding="utf-8")
        return _update(eng, "--prompts")

    outcome, result = _during_first_task(eng, harness, act)

    assert result.exit_code == 0, result.output
    assert "impl.md" in result.output
    assert outcome.ok, outcome.error
    assert harness.sent == {"T-1": "old T-1", "T-2": "new T-2"}
    journaled = [e for e in _events(outcome.events_path) if isinstance(e, WaveUpdatedEvent)]
    assert [(e.prompts, e.policy) for e in journaled] == [(True, False)]


def test_update_policy_gives_the_router_the_new_limits_and_names_them(tmp_path: Path) -> None:
    override = RouteOverride(stop_at={"acct": StopAtOverride(seven_day=0.5)})
    eng, harness, policy_path, prompt = _setup(tmp_path, override=override)

    def act() -> Any:
        prompt.write_text("new {{task.id}}", encoding="utf-8")
        data = _policy_data(extra={"harness": "claude", "models": {"task": "opus"}})
        data["accounts"]["acct"]["stop_at"] = {"five_hour": 0.9}
        data["routes"]["task"] = ["acct", "extra"]
        _write_policy(policy_path, data)
        return _update(eng, "--policy")

    outcome, result = _during_first_task(eng, harness, act)

    assert result.exit_code == 0, result.output
    assert "accounts.acct.stop_at.five_hour: 0.75 -> 0.9" in result.output
    assert "routes.task" in result.output
    assert eng.router is not None
    assert eng.router.spec.accounts["acct"].stop_at.at(0) == (0.9, 0.5)  # --stop-at still holds
    assert "extra" in eng.router.spec.accounts
    assert outcome.ok, outcome.error
    assert harness.sent["T-2"] == "old T-2"  # the prompts were not asked for


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ({"accounts": {"acct": {"harness": "claude", "nonsense": 1}}}, "nonsense"),
        ({"accounts": {"other": {"harness": "claude", "models": {"task": "opus"}}}, "routes": {"task": ["other"]}}, "acct"),
    ],
    ids=["invalid", "account-removed"],
)
def test_update_refuses_a_policy_the_wave_cannot_take(
    tmp_path: Path, data: dict[str, Any], reason: str
) -> None:
    eng, harness, policy_path, prompt = _setup(tmp_path)

    def act() -> Any:
        prompt.write_text("new {{task.id}}", encoding="utf-8")
        _write_policy(policy_path, data)
        return _update(eng, "--policy", "--prompts")

    outcome, result = _during_first_task(eng, harness, act)

    assert result.exit_code == 1, result.output
    assert reason in result.output
    assert eng.router is not None
    assert list(eng.router.spec.accounts) == ["acct"]
    assert outcome.ok, outcome.error
    assert harness.sent["T-2"] == "old T-2"  # nothing of a refused update is taken


def test_update_needs_a_running_wave_and_a_choice(tmp_path: Path) -> None:
    nothing = _invoke("wave", "update", "--runs-dir", str(tmp_path))
    assert nothing.exit_code == 1 and "--policy" in nothing.output
    idle = _invoke("wave", "update", "--policy", "--runs-dir", str(tmp_path))
    assert idle.exit_code == 1 and "no wave is running" in idle.output
