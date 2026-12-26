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
    assert list(prompt_files(text, (tmp_path,), template=text)) == []


def test_a_prompt_path_that_exists_is_read_as_a_file(tmp_path: Path) -> None:
    (tmp_path / "implement.md").write_text("FILE {{task.id}}", encoding="utf-8")
    assert _sent(tmp_path, _wf("implement.md"), "short") == "FILE TASK-41"


def _outside(tmp_path: Path) -> tuple[Path, Path]:
    """A workflow directory and a file beside it, outside every prompt directory."""
    flow = tmp_path / "flow"
    flow.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    return flow, secret


@pytest.mark.parametrize("spelling", ["absolute", "dots", "link"])
def test_a_placeholder_cannot_name_a_file_outside_the_prompt_directories(tmp_path: Path, spelling: str) -> None:
    flow, secret = _outside(tmp_path)
    (flow / "link.md").symlink_to(secret)
    text = {"absolute": str(secret), "dots": "../secret.txt", "link": "link.md"}[spelling]
    wf = _wf("{{task.description}}", resume_prompt="{{task.description}}")
    assert _sent(flow, wf, text) == text


@pytest.mark.parametrize("spelling", ["absolute", "dots"])
def test_a_fingerprint_reads_no_file_a_placeholder_names_outside(tmp_path: Path, spelling: str) -> None:
    flow, secret = _outside(tmp_path)
    text = {"absolute": str(secret), "dots": "../secret.txt"}[spelling]
    mod = _wf("{{task.description}}").modules["impl"]
    before = module_fingerprint(mod, flow, prompt_ref=text)
    secret.write_text("CHANGED", encoding="utf-8")
    assert module_fingerprint(mod, flow, prompt_ref=text) == before


def test_text_that_begins_with_a_path_without_access_is_sent_as_text(tmp_path: Path) -> None:
    flow, _ = _outside(tmp_path)
    locked = tmp_path / "locked"
    locked.mkdir(mode=0)
    text = f"{locked}/.bashrc is wrong. Fix it."
    try:
        assert _sent(flow, _wf("{{task.description}}"), text) == text
        assert module_fingerprint(_wf("{{task.description}}").modules["impl"], flow, prompt_ref=text)
    finally:
        locked.chmod(0o700)


def test_text_that_the_filesystem_refuses_to_examine_is_sent_as_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path) -> bool:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(Path, "is_file", refuse)
    assert list(prompt_files("/x/y", (tmp_path,), template="{{a}}")) == []
    with pytest.raises(PermissionError):
        list(prompt_files("/x/y", (tmp_path,), template="/x/y"))


@pytest.mark.parametrize("template", ["split-{{task.id}}.md", "prompts/{{task.id}}.md"])
def test_a_templated_path_inside_the_workflow_directory_is_read(tmp_path: Path, template: str) -> None:
    file = tmp_path / template.replace("{{task.id}}", "TASK-41")
    file.parent.mkdir(exist_ok=True)
    file.write_text("FILE", encoding="utf-8")
    assert _sent(tmp_path, _wf(template), "short") == "FILE"


@pytest.mark.parametrize("folder", ["absolute", "relative"])
def test_a_templated_path_in_the_folder_the_author_wrote_is_read(tmp_path: Path, folder: str) -> None:
    flow, _ = _outside(tmp_path)
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "TASK-41.md").write_text("SHARED", encoding="utf-8")
    prefix = f"{tmp_path}/shared" if folder == "absolute" else "../shared"
    assert _sent(flow, _wf(prefix + "/{{task.id}}.md"), "short") == "SHARED"
    # the folder bounds what the placeholder may name
    assert _sent(flow, _wf(prefix + "/{{task.description}}"), "../secret.txt") == f"{prefix}/../secret.txt"


@pytest.mark.parametrize("spelling", ["absolute", "dots"])
def test_a_path_the_author_wrote_is_read_from_anywhere(tmp_path: Path, spelling: str) -> None:
    flow, secret = _outside(tmp_path)
    assert _sent(flow, _wf(str(secret) if spelling == "absolute" else "../secret.txt"), "short") == "SECRET"
