"""A prompt value is the file it names when one exists, else the prompt text itself."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from test_engine_and_cli import FakeHarness
from test_prompt_artifacts import _FakeTasks, _ok_exec, _task

from dopflow.engine import StepEngine
from dopflow.engine.resume_config import module_fingerprint
from dopflow.prompt_files import prompt_files
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider
from dopflow.validation import all_prompt_texts, validate_workflow

# longer than one file name (255 bytes), than a whole path (4096), and both as one name and as many
LONG = {
    "name": "x" * 300,
    "path": "word/" * 1000,
    "umlauts": "ä" * 200,
    "lines": "A long task description.\n" * 400,
}


def _wf(prompt: str, resume_prompt: str | None = None) -> WorkflowSpec:
    mod: dict[str, Any] = {"type": "agent", "requires": "llm(task:standard)", "prompt": prompt}
    if resume_prompt is not None:
        mod["resume_prompt"] = resume_prompt
    return WorkflowSpec.model_validate({"name": "w", "modules": {"impl": mod}, "flows": {"build": [{"use": "impl"}]}})


def _sent(tmp_path: Path, wf: WorkflowSpec, description: str) -> str:
    """The prompt one run of `wf` sends for a task with `description`."""
    sent: list[str] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        sent.append(req.prompt)
        return SessionResult(ok=True, session_id="s", text="done")

    task = _task().model_copy(update={"description": description})
    engine = StepEngine(
        wf,
        workflow_dir=tmp_path,
        runs_dir=tmp_path / "runs",
        tasks=_FakeTasks(task),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=_ok_exec,
    )
    outcome = asyncio.run(engine.run(only_task=task.id))
    assert outcome.ok, outcome.error
    return sent[0]


@pytest.mark.parametrize("text", LONG.values(), ids=LONG)
def test_a_run_sends_an_inline_prompt_that_renders_long(tmp_path: Path, text: str) -> None:
    assert _sent(tmp_path, _wf("Do: {{task.description}}"), text) == f"Do: {text}"


@pytest.mark.parametrize("text", LONG.values(), ids=LONG)
def test_long_inline_prompts_are_read_as_text_everywhere(tmp_path: Path, text: str) -> None:
    wf = _wf(text, resume_prompt=text)
    mod = wf.modules["impl"]
    assert all_prompt_texts(wf, tmp_path) == {"impl": text, "impl:resume": text}
    validate_workflow(wf, tmp_path)
    assert module_fingerprint(mod, tmp_path)
    assert list(prompt_files(text, (tmp_path,))) == []


def test_a_prompt_path_that_exists_is_read_as_a_file(tmp_path: Path) -> None:
    (tmp_path / "implement.md").write_text("FILE {{task.id}}", encoding="utf-8")
    assert _sent(tmp_path, _wf("implement.md"), "short") == "FILE TASK-41"
