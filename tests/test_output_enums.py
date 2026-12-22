"""A declared output may carry an enum: the closed set of string values it takes. A delivered value
outside it fails the node, and `dop validate` rejects a condition comparing it to a literal outside it."""

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine, extract_outputs
from dopflow.outputs import OutputError, read_outputs, validate_value, write_declared
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

VERDICTS = ["fix", "escalate", "abort"]
DIAGNOSE = {"type": "agent", "prompt": "diagnose", "outputs": [{"name": "diagnosis.verdict", "enum": VERDICTS}]}
ENUMS = {"diagnosis.verdict": VERDICTS}


def _data(step: dict[str, Any] | None = None, **diagnose: Any) -> dict[str, Any]:
    return {
        "name": "t",
        "modules": {
            "diagnose": {**DIAGNOSE, **diagnose},
            "fix": {"type": "agent", "prompt": "fix {{diagnosis.verdict}}"},
        },
        "flows": {"build": [{"use": "diagnose"}, {"use": "fix", **(step or {})}]},
    }


# ------------------------------------------------------------------ declaring (AC #1)


def test_a_module_declares_an_enum_output() -> None:
    mod = WorkflowSpec.model_validate(_data()).modules["diagnose"]
    assert mod.outputs == ["diagnosis.verdict"]
    assert mod.output_enums == ENUMS


def test_an_empty_enum_is_rejected() -> None:
    with pytest.raises(ValidationError, match="enum"):
        WorkflowSpec.model_validate(_data(outputs=[{"name": "diagnosis.verdict", "enum": []}]))


def test_an_enum_on_a_typed_output_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"diagnose\.findings.*enum"):
        WorkflowSpec.model_validate(_data(outputs=[{"name": "diagnose.findings", "enum": ["a"]}]))


def test_declared_json_carries_the_enum(tmp_path: Path) -> None:
    write_declared(tmp_path, ["diagnosis.verdict", "diagnosis.note"], enums=ENUMS)
    declared = json.loads((tmp_path / "declared.json").read_text())["outputs"]
    assert declared["diagnosis.verdict"]["schema"] == {"type": "string", "enum": VERDICTS}
    assert declared["diagnosis.note"]["schema"] == {}


def test_validate_value_rejects_a_value_outside_the_enum() -> None:
    assert validate_value("diagnosis.verdict", "fix", VERDICTS) == "fix"
    with pytest.raises(OutputError, match=r"invalid output diagnosis\.verdict.*fix, escalate, abort"):
        validate_value("diagnosis.verdict", "escalte", VERDICTS)
    with pytest.raises(OutputError, match="invalid output diagnosis.verdict"):
        validate_value("diagnosis.verdict", 1, VERDICTS)
    assert validate_value("diagnosis.verdict", "anything") == "anything"


def test_a_file_or_fence_outside_the_enum_fails(tmp_path: Path) -> None:
    (tmp_path / "diagnosis.verdict.json").write_text(json.dumps("escalte"), encoding="utf-8")
    with pytest.raises(OutputError, match="escalte"):
        read_outputs(tmp_path, ["diagnosis.verdict"], enums=ENUMS)
    fence = "```json\n" + json.dumps({"diagnosis.verdict": "escalte"}) + "\n```"
    with pytest.raises(OutputError, match="escalte"):
        extract_outputs(fence, ["diagnosis.verdict"], enums=ENUMS)
    assert extract_outputs(fence.replace("escalte", "abort"), ["diagnosis.verdict"], enums=ENUMS) == {
        "diagnosis.verdict": "abort"
    }


def test_dop_output_rejects_a_value_outside_the_enum(tmp_path: Path) -> None:
    write_declared(tmp_path, ["diagnosis.verdict"], enums=ENUMS)
    env = {"DOP_OUTPUT_DIR": str(tmp_path)}
    res = CliRunner(env=env).invoke(app, ["output", "diagnosis.verdict", '"escalte"'])
    assert res.exit_code != 0
    assert "escalate" in res.output and '"enum"' in res.output
    assert not (tmp_path / "diagnosis.verdict.json").exists()
    res = CliRunner(env=env).invoke(app, ["output", "diagnosis.verdict", '"escalate"'])
    assert res.exit_code == 0, res.output


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _run(repo: Path, tmp_path: Path, act: Any, exec_cmd: str | None = None) -> list[dict[str, Any]]:
    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            return SessionResult(ok=True, session_id="s", text=act(req))

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    module = DIAGNOSE if exec_cmd is None else {"type": "exec", "cmd": exec_cmd, "outputs": DIAGNOSE["outputs"]}
    wf = WorkflowSpec.model_validate(
        {"name": "t", "modules": {"diagnose": module}, "flows": {"build": [{"use": "diagnose"}]}}
    )
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False), harness_factory=lambda name: Harness()
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    return [json.loads(line) for line in outcome.events_path.read_text().splitlines()]


def _terminal(events: list[dict[str, Any]]) -> dict[str, Any]:
    return next(e for e in events if e["event"] in ("node_completed", "node_failed"))


def test_a_session_file_outside_the_enum_fails_the_node(repo: Path, tmp_path: Path) -> None:
    def act(req: SessionRequest) -> str:
        out = Path(req.env["DOP_OUTPUT_DIR"])
        assert json.loads((out / "declared.json").read_text())["outputs"]["diagnosis.verdict"]["schema"]["enum"] == VERDICTS
        (out / "diagnosis.verdict.json").write_text(json.dumps("escalte"), encoding="utf-8")
        return ""

    failed = _terminal(_run(repo, tmp_path, act))
    assert failed["event"] == "node_failed"
    assert "escalte" in failed["error"]


def test_a_session_value_inside_the_enum_completes(repo: Path, tmp_path: Path) -> None:
    done = _terminal(_run(repo, tmp_path, lambda req: '```json\n{"diagnosis.verdict": "fix"}\n```'))
    assert done["event"] == "node_completed", done
    assert done["outputs"] == {"diagnosis.verdict": "fix"}


def test_an_exec_stdout_outside_the_enum_fails_the_node(repo: Path, tmp_path: Path) -> None:
    failed = _terminal(_run(repo, tmp_path, None, exec_cmd="""echo '{"diagnosis.verdict": "nope"}'"""))
    assert failed["event"] == "node_failed"
    assert "nope" in failed["error"]


# ------------------------------------------------------------------ conditions (AC #2, #3)


@pytest.mark.parametrize(
    ("step", "what"),
    [
        ({"when": "diagnosis.verdict == 'escalte'"}, "when"),
        ({"when": "run.fresh and not diagnosis.verdict != \"escalte\""}, "when"),
        ({"when": "'escalte' == diagnosis.verdict"}, "when"),
        ({"on_fail": {"goto": "diagnose", "max": 1, "when": "diagnosis.verdict == 'escalte'"}}, "on_fail.when"),
    ],
)
def test_a_comparison_with_a_literal_outside_the_enum_is_rejected(step: dict[str, Any], what: str) -> None:
    with pytest.raises(ValidationError) as exc:
        WorkflowSpec.model_validate(_data(step))
    msg = str(exc.value)
    assert "flow 'build' step 'fix'" in msg
    assert what in msg
    assert "'diagnosis.verdict'" in msg and "'escalte'" in msg and "fix, escalate, abort" in msg


@pytest.mark.parametrize(
    "when",
    [
        "diagnosis.verdict == 'escalate'",
        "diagnosis.verdict != 'abort' or diagnosis.verdict == 'fix'",
        "diagnosis.verdict",
        "task.title == 'escalte'",
    ],
)
def test_a_comparison_inside_the_enum_validates(when: str) -> None:
    WorkflowSpec.model_validate(_data({"when": when}))


def test_an_output_without_enum_compares_to_any_literal() -> None:
    data = _data({"when": "diagnosis.verdict == 'escalte'"}, outputs=["diagnosis.verdict"])
    WorkflowSpec.model_validate(data)


def test_dop_validate_names_flow_step_key_literal_and_allowed_values(tmp_path: Path) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(yaml.safe_dump(_data({"when": "diagnosis.verdict == 'escalte'"})), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    for part in ("build", "fix", "diagnosis.verdict", "escalte", "fix, escalate, abort"):
        assert part in res.output
