"""A run over a resumed agy conversation journals each attempt's own usage and estimated cost, also
after an attempt that failed."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeCompletedEvent, NodeFailedEvent, NodeStartedEvent
from dopflow.plugin import TokenUsage
from dopflow.report import build_report
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider, Recording, RecordingSpawner
from dopflow_agy.harness import AgyHarness

FIXTURES = Path(__file__).parent / "fixtures"
MODEL = "gemini-4-neon-medium"
PRICE = {"input": 1.25, "output": 10.0, "cache_read": 0.125}
# what each of the three recorded attempts used in its own steps
OWN = [
    TokenUsage(input=128121, output=21253, thinking=5742, cache_read=2079893),
    TokenUsage(input=21661, output=1909, thinking=732, cache_read=680688),
    TokenUsage(input=156376, output=15503, thinking=2483, cache_read=2551752),
]


def test_each_attempt_books_its_own_split_and_cost(tmp_path: Path) -> None:
    workflow = WorkflowSpec.model_validate(
        {
            "name": "w",
            "tasks": {"provider": "yaml"},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do work"},
                "gate": {"type": "exec", "cmd": "gate"},
            },
            "flows": {
                "build": [
                    {"use": "impl", "on_fail": {"goto": "impl", "session": "resume", "max": 1}},
                    {"use": "gate", "on_fail": {"goto": "impl", "session": "resume", "max": 1}},
                ]
            },
        }
    )
    policy = PolicySpec.model_validate(
        {
            "accounts": {"agy": {"harness": "agy", "models": {"task": MODEL}, "prices": {MODEL: PRICE}}},
            "routes": {"task:standard": ["agy"]},
        }
    )
    # attempt 2 reports its result and exits with an error
    spawner = RecordingSpawner(Recording(lines=[]))
    recordings = iter(
        Recording.from_file(FIXTURES / f"agy_resumed_{n}.jsonl", returncode=int(n == 2)) for n in (1, 2, 3)
    )

    async def spawn(argv, **kwargs):
        spawner.recording = next(recordings)
        return await spawner(argv, **kwargs)

    gate = iter([1, 0])

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(next(gate))

    engine = StepEngine(
        workflow,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(policy),
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: AgyHarness(spawner=spawn, config_dir=tmp_path / "gemini"),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error

    (run_dir,) = (p for p in (tmp_path / "runs").iterdir() if (p / "events.jsonl").is_file())
    events = EventJournal(run_dir).read_events()
    # the journal says which adapter counted, so the report marks none of these attempts
    started = [ev for ev in events if isinstance(ev, NodeStartedEvent) and ev.node_id.endswith("impl")]
    assert [ev.adapter_contract for ev in started] == [AgyHarness.contract_version] * 3
    assert build_report(EventJournal(run_dir))["overcounted_attempts"] == 0
    booked = [
        ev
        for ev in events
        if isinstance(ev, NodeCompletedEvent | NodeFailedEvent) and ev.node_id.endswith("impl")
    ]
    assert [type(ev) for ev in booked] == [NodeCompletedEvent, NodeFailedEvent, NodeCompletedEvent]
    assert [ev.usage for ev in booked] == OWN
    assert [ev.cost_usd_estimated for ev in booked] == pytest.approx(
        [(u.input * 1.25 + u.output * 10.0 + u.cache_read * 0.125) / 1_000_000 for u in OWN], abs=1e-6
    )
