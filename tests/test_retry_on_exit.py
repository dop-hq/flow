"""An exec node whose command ends with a `retry_on_exit` code runs it again after a wait, in the same
attempt, before the node fails; after `max` retries the run parks with the last output as the reason."""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import dopflow.engine.nodes
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
)
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec
from dopflow.testing.fake_adapter import FakeRunnerAdapter
from dopflow.testing.fake_providers import FakeTaskProvider, FakeWorkspaceProvider


def _wf(retry: dict[str, Any], **extra: Any) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "retry-wf",
            "entry": "build",
            "modules": {"gate": {"type": "exec", "cmd": "gate {{task.id}}", "retry_on_exit": retry, **extra}},
            "flows": {"build": [{"id": "gate", "use": "gate"}]},
        }
    )


def _run(tmp_path: Path, wf: WorkflowSpec, codes: list[int]) -> tuple[Any, list[Any], list[str]]:
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        calls.append(cmd)
        code = codes[min(len(calls) - 1, len(codes) - 1)]
        return ExecResult(returncode=code, stderr=f"exit {code} on call {len(calls)}\n")

    engine = StepEngine(
        wf,
        tasks=FakeTaskProvider([Task(id="T-1", title="Gate")]),
        workspace=FakeWorkspaceProvider(tmp_path / "ws", commits=True),
        harness_factory=lambda _n: FakeRunnerAdapter(),
        exec_runner=runner,
        runs_dir=tmp_path / "runs",
    )
    out = asyncio.run(engine.run(only_task="T-1"))
    return out, list(EventJournal(tmp_path / "runs" / out.run_id).read_events()), calls


def test_schema_accepts_the_key_on_exec_only_and_refuses_an_overlap_with_park_on_exit() -> None:
    wf = _wf({"codes": [76, 77], "max": 3, "wait_seconds": 5})
    spec = wf.modules["gate"].retry_on_exit
    assert spec is not None and spec.codes == [76, 77] and spec.max == 3 and spec.wait_seconds == 5
    assert _wf({"codes": [76]}).modules["gate"].retry_on_exit.max == 3  # type: ignore[union-attr]
    with pytest.raises(ValidationError, match="only an exec module may set retry_on_exit"):
        WorkflowSpec.model_validate(
            {
                "name": "x",
                "modules": {"a": {"type": "agent", "prompt": "p", "retry_on_exit": {"codes": [76]}}},
                "flows": {"build": [{"use": "a"}]},
            }
        )
    with pytest.raises(ValidationError, match="park_on_exit"):
        _wf({"codes": [76, 79]}, park_on_exit=79)
    with pytest.raises(ValidationError):
        _wf({"codes": []})


def test_a_listed_code_runs_the_command_again_in_the_same_attempt_until_it_ends_with_0(tmp_path: Path) -> None:
    out, events, calls = _run(tmp_path, _wf({"codes": [76], "max": 3, "wait_seconds": 0}), [76, 76, 0])
    assert out.ok
    assert len(calls) == 3
    assert len([e for e in events if isinstance(e, NodeStartedEvent)]) == 1
    done = [e for e in events if isinstance(e, NodeCompletedEvent)]
    assert len(done) == 1 and done[0].exit_code == 0
    log = next((tmp_path / "runs" / out.run_id / "logs").glob("*gate*.log")).read_text(encoding="utf-8")
    assert log.count("retry 1/3") == 1 and log.count("retry 2/3") == 1


def test_an_unlisted_code_fails_at_once(tmp_path: Path) -> None:
    out, events, calls = _run(tmp_path, _wf({"codes": [76], "max": 3, "wait_seconds": 0}), [1])
    assert not out.ok and len(calls) == 1
    assert [e.exit_code for e in events if isinstance(e, NodeFailedEvent)] == [1]


def test_after_max_retries_the_run_parks_with_the_last_output_as_reason(tmp_path: Path) -> None:
    out, events, calls = _run(tmp_path, _wf({"codes": [76], "max": 2, "wait_seconds": 0}), [76])
    assert out.parked
    assert len(calls) == 3  # the first run and two retries
    waiting = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert len(waiting) == 1 and waiting[0].exit_code == 76 and "call 3" in waiting[0].reason
    assert not [e for e in events if isinstance(e, NodeFailedEvent)]


def test_a_retry_whose_log_line_cannot_be_written_still_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    append_log = dopflow.engine.nodes._append_log

    def full_on_retry(path: Path, lines: list[str]) -> None:
        if any("retry" in line for line in lines):
            raise OSError(errno.ENOSPC, "No space left on device")
        append_log(path, lines)

    monkeypatch.setattr(dopflow.engine.nodes, "_append_log", full_on_retry)
    out, events, calls = _run(tmp_path, _wf({"codes": [76], "max": 3, "wait_seconds": 0}), [76, 0])
    assert out.ok and len(calls) == 2
    assert [e.exit_code for e in events if isinstance(e, NodeCompletedEvent)] == [0]
