"""A workflow file that `extends` another: the merge, variable expansion, the lookup of prompt and
board paths, the files its errors name, and resuming on the merged workflow the run started with."""

import asyncio
import hashlib
import json
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import test_wave as wave_tests
import yaml
from test_resume_config import (
    _engine,
    _fake_tasks,
    _FakeHarness,
    _interrupt_after_prep,
    _write_tasks,
)
from test_wave_resume import _interrupt
from typer.testing import CliRunner

from dopflow import cli
from dopflow.cli import _wave_workflow, app
from dopflow.engine import (
    ExecResult,
    StepEngine,
    WaveRefused,
    build_plan,
    unfinished_merged_workflow,
)
from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    RunStartedEvent,
    WorkflowChangedEvent,
    kept_lane_tasks,
    list_run_journals,
    overtaking_run,
    run_hold,
)
from dopflow.json_schema import json_schema
from dopflow.ownership import run_lock
from dopflow.protocols import Task
from dopflow.rules import parse_intake_filters
from dopflow.run_read import read_journaled_workflow, read_workflow
from dopflow.schema import load_workflow
from dopflow.validation import validate_workflow
from dopflow.workflow_files import WorkflowFileError, current_source

runner = CliRunner()


def _write(path: Path, doc: dict[str, Any] | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc if isinstance(doc, str) else yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _base_doc() -> dict[str, Any]:
    return {
        "name": "dev",
        "tasks": {"provider": "backlog-md", "blocked_label": "blocked", "options": {"board": "board"}},
        "intake": {"exclude_labels": ["host"]},
        "modules": {
            "gate": {"type": "exec", "cmd": "gate-base ${HOME}", "access": "read-only"},
            "impl": {"type": "agent", "requires": "llm(task)", "prompt": "prompts/impl.md"},
        },
        "flows": {"build": [{"use": "impl"}, {"use": "gate"}]},
    }


def _spec_dump(path: Path) -> dict[str, Any]:
    return load_workflow(path).model_dump(mode="json")


# ------------------------------------------------------------------ the merge


def test_a_workflow_with_extends_loads_as_the_base_with_exactly_the_overridden_values_replaced(
    tmp_path: Path,
) -> None:
    base = _write(tmp_path / "base.yaml", _base_doc())
    child = _write(
        tmp_path / "repo" / "dopflow.yaml",
        {
            "extends": "../base.yaml",
            "intake": {"exclude_labels": ["mine"], "labels": ["repo:child"]},
            "modules": {"gate": {"cmd": "gate-child"}, "extra": {"type": "exec", "cmd": "extra"}},
            "flows": {"build": [{"use": "gate"}]},
        },
    )

    expected = load_workflow(base).model_dump(mode="json")
    merged = _spec_dump(child)
    # a list replaces the base's, a mapping merges key by key
    assert merged["intake"]["labels"] == ["repo:child"]
    assert merged["intake"]["exclude_labels"] == ["mine"]
    assert merged["tasks"]["blocked_label"] == "blocked"
    assert merged["modules"]["gate"]["cmd"] == "gate-child"
    assert merged["modules"]["gate"]["access"] == "read-only"
    assert [s["use"] for s in merged["flows"]["build"]] == ["gate"]
    assert list(merged["modules"]) == ["gate", "impl", "extra"]
    expected["intake"]["labels"] = ["repo:child"]
    expected["intake"]["exclude_labels"] = ["mine"]
    expected["modules"]["gate"]["cmd"] = "gate-child"
    expected["modules"]["extra"] = merged["modules"]["extra"]
    expected["flows"]["build"] = merged["flows"]["build"]
    # the base's relative board is made absolute from the base
    expected["tasks"]["options"]["board"] = str(tmp_path / "board")
    assert merged == expected


def test_a_base_may_extend_another_base_and_the_nearer_file_wins(tmp_path: Path) -> None:
    _write(tmp_path / "root.yaml", _base_doc())
    _write(
        tmp_path / "team" / "team.yaml",
        {"extends": "../root.yaml", "name": "team", "modules": {"gate": {"cmd": "gate-team"}}},
    )
    child = _write(
        tmp_path / "team" / "repo" / "dopflow.yaml",
        {"extends": "../team.yaml", "modules": {"gate": {"access": "worktree-write"}}},
    )

    wf = load_workflow(child)

    assert wf.name == "team"
    assert wf.modules["gate"].cmd == "gate-team"
    assert wf.modules["gate"].access == "worktree-write"
    assert wf.extends_files == (tmp_path / "team" / "team.yaml", tmp_path / "root.yaml")


def test_a_workflow_without_extends_keeps_its_bytes_and_relative_board(tmp_path: Path) -> None:
    path = _write(tmp_path / "workflow.yaml", _base_doc())
    wf = load_workflow(path)
    assert wf.source == path.read_bytes()
    assert wf.tasks.options["board"] == "board"
    assert wf.extends_files == ()


# ------------------------------------------------------------------ variables


def test_variables_expand_in_extends_board_and_prompt_paths_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOP_HOME", str(tmp_path / "home"))
    doc = _base_doc()
    doc["tasks"]["options"] = {"board": "${DOP_HOME}/board"}
    doc["modules"]["impl"] = {
        "type": "agent",
        "requires": "llm(task)",
        "prompt": "$DOP_HOME/prompts/{{task.tier}}.md",
        "resume_prompt": "Go on in $DOP_HOME with {{task.id}}",
    }
    doc["modules"]["inline"] = {"type": "agent", "requires": "llm(task)", "prompt": "Keep $UNSET_ONE as it is"}
    doc["description"] = "lives in $DOP_HOME"
    _write(tmp_path / "home" / "base.yaml", doc)
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "$DOP_HOME/base.yaml"})

    wf = load_workflow(child)

    home = tmp_path / "home"
    assert wf.tasks.options["board"] == f"{home}/board"
    assert wf.modules["impl"].prompt == f"{home}/prompts/{{{{task.tier}}}}.md"
    assert wf.modules["impl"].resume_prompt == "Go on in $DOP_HOME with {{task.id}}"  # text, no path
    assert wf.modules["inline"].prompt == "Keep $UNSET_ONE as it is"
    assert wf.modules["gate"].cmd == "gate-base ${HOME}"  # the shell expands it
    assert wf.description == "lives in $DOP_HOME"


def test_variables_expand_in_a_workflow_without_extends_and_its_source_holds_the_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOP_HOME", "/opt/dop")
    doc = _base_doc()
    doc["tasks"]["options"] = {"board": "$DOP_HOME/board"}
    wf = load_workflow(_write(tmp_path / "workflow.yaml", doc))
    assert wf.tasks.options["board"] == "/opt/dop/board"
    assert wf.source is not None and b"/opt/dop/board" in wf.source


def test_a_yaml_alias_is_expanded_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOP_DIR", "/a/$DOP_LITERAL")
    text = """
name: demo
modules:
  one: &agent {type: agent, requires: llm(task), prompt: $DOP_DIR/p.md}
  two: *agent
flows:
  build: [{use: one}, {use: two}]
"""
    wf = load_workflow(_write(tmp_path / "workflow.yaml", text))
    assert wf.modules["one"].prompt == wf.modules["two"].prompt == "/a/$DOP_LITERAL/p.md"


# ------------------------------------------------------------------ dop validate


def _unwrapped(text: str) -> str:
    """`text` without whitespace: the console wraps anywhere in a long path."""
    return "".join(text.split())


def _validate(path: Path) -> tuple[int, str]:
    result = runner.invoke(app, ["validate", str(path), "--repo", str(path.parent)])
    return result.exit_code, _unwrapped(result.output)


def test_validate_reports_a_missing_base_naming_the_file_that_states_it(tmp_path: Path) -> None:
    child = _write(tmp_path / "child.yaml", {"extends": "nowhere.yaml"})
    code, output = _validate(child)
    assert code == 1
    assert _unwrapped(f"{child}: extends: no workflow file at {tmp_path / 'nowhere.yaml'}") in output


def test_validate_reports_a_cycle_naming_the_files(tmp_path: Path) -> None:
    one = _write(tmp_path / "one.yaml", {"extends": "two.yaml"})
    two = _write(tmp_path / "two.yaml", {"extends": "one.yaml"})
    code, output = _validate(one)
    assert code == 1
    assert _unwrapped(f"{two}: extends forms a cycle: {one} -> {two} -> {one}") in output

    itself = _write(tmp_path / "self.yaml", {"extends": "self.yaml"})
    code, output = _validate(itself)
    assert code == 1 and "formsacycle" in output


@pytest.mark.parametrize(
    ("doc", "key"),
    [
        ({"extends": "$DOP_UNSET/base.yaml"}, "extends"),
        ({"tasks": {"options": {"board": "${DOP_UNSET}/b"}}}, "tasks.options.board"),
        ({"modules": {"impl": {"prompt": "$DOP_UNSET/p.md"}}}, "modules.impl.prompt"),
        ({"modules": {"impl": {"resume_prompt": "$DOP_UNSET/p.md"}}}, "modules.impl.resume_prompt"),
    ],
)
def test_validate_reports_an_unset_variable_naming_the_file_and_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, doc: dict[str, Any], key: str
) -> None:
    monkeypatch.delenv("DOP_UNSET", raising=False)
    _write(tmp_path / "base.yaml", _base_doc())
    base = _write(tmp_path / "mid.yaml", {"extends": "base.yaml", **doc} if key != "extends" else doc)
    child = _write(tmp_path / "child.yaml", {"extends": "mid.yaml"})
    code, output = _validate(child)
    assert code == 1
    assert _unwrapped(f"{base}: {key}: environment variable DOP_UNSET is not set") in output


def test_a_shell_default_in_a_path_is_refused(tmp_path: Path) -> None:
    child = _write(tmp_path / "child.yaml", {"extends": "${DOP_HOME:-.}/base.yaml"})
    with pytest.raises(WorkflowFileError, match="is no variable reference"):
        load_workflow(child)


def test_a_base_that_is_no_yaml_is_named(tmp_path: Path) -> None:
    base = _write(tmp_path / "base.yaml", "a: [")
    child = _write(tmp_path / "child.yaml", {"extends": "base.yaml"})
    with pytest.raises(WorkflowFileError, match=str(base)):
        load_workflow(child)


def test_an_invalid_merged_workflow_names_the_file_that_states_each_key(tmp_path: Path) -> None:
    doc = _base_doc()
    doc["flows"]["build"].append({"use": "nothing"})
    base = _write(tmp_path / "base.yaml", doc)
    child = _write(
        tmp_path / "child.yaml", {"extends": "base.yaml", "modules": {"gate": {"typo": 1}}, "unknown": True}
    )
    with pytest.raises(WorkflowFileError) as caught:
        load_workflow(child)
    lines = str(caught.value).splitlines()
    assert next(line for line in lines if "modules.gate.typo" in line).endswith(f"(stated in {child})")
    assert next(line for line in lines if "unknown:" in line).endswith(f"(stated in {child})")

    child.write_text("extends: base.yaml\n", encoding="utf-8")
    code, output = _validate(child)
    assert code == 1
    assert _unwrapped(f"references unknown module 'nothing' (stated in {base})") in output


def test_a_missing_key_of_a_merged_mapping_names_every_file_that_adds_to_it(tmp_path: Path) -> None:
    doc = _base_doc()
    del doc["modules"]["gate"]["cmd"]
    base = _write(tmp_path / "base.yaml", doc)
    child = _write(tmp_path / "child.yaml", {"extends": "base.yaml", "modules": {"gate": {"access": "read-only"}}})
    with pytest.raises(WorkflowFileError) as caught:
        load_workflow(child)
    assert f"(stated in {child}, {base})" in str(caught.value)


def _load_errors(path: Path) -> list[str]:
    with pytest.raises(WorkflowFileError) as caught:
        load_workflow(path)
    return str(caught.value).splitlines()[1:]


@pytest.mark.parametrize(
    ("override", "states"),
    [({"description": "mine"}, "base"), ({"steps": [{"use": "gate", "typo": 1}]}, "child")],
)
def test_an_error_in_a_step_of_a_described_flow_names_the_file_that_states_the_steps(
    tmp_path: Path, override: dict[str, Any], states: str
) -> None:
    doc = _base_doc()
    doc["flows"]["build"] = {"description": "builds", "steps": [{"use": "gate", "typo": 1}]}
    files = {
        "base": _write(tmp_path / "base.yaml", doc),
        "child": _write(tmp_path / "child.yaml", {"extends": "base.yaml", "flows": {"build": override}}),
    }
    (line,) = _load_errors(files["child"])
    assert line.startswith("  flows.build.0.typo:")
    assert line.endswith(f"(stated in {files[states]})")


@pytest.mark.parametrize("states", ["base", "child"])
def test_an_invalid_flow_description_names_the_file_that_states_it(tmp_path: Path, states: str) -> None:
    doc = _base_doc()
    doc["flows"]["build"] = {"description": " " if states == "base" else "builds", "steps": [{"use": "gate"}]}
    override = {"steps": [{"use": "gate"}]} if states == "base" else {"description": " "}
    files = {
        "base": _write(tmp_path / "base.yaml", doc),
        "child": _write(tmp_path / "child.yaml", {"extends": "base.yaml", "flows": {"build": override}}),
    }
    (line,) = _load_errors(files["child"])
    assert line.startswith("  flow_descriptions.build:")
    assert line.endswith(f"(stated in {files[states]})")


@pytest.mark.parametrize(
    "entry", [{"name": "a.b", "enum": "no"}, {"name": "a.b", "optional": "maybe"}, {"name": "a.b", "typo": 1}]
)
def test_an_invalid_output_entry_names_the_file_that_states_the_outputs(
    tmp_path: Path, entry: dict[str, Any]
) -> None:
    _write(tmp_path / "base.yaml", _base_doc())
    child = _write(tmp_path / "child.yaml", {"extends": "base.yaml", "modules": {"gate": {"outputs": [entry]}}})
    (line,) = _load_errors(child)
    assert line.endswith(f"(stated in {child})")


def test_an_error_that_names_its_key_in_words_names_the_file_that_states_it(tmp_path: Path) -> None:
    doc = _base_doc()
    doc["tasks"] = {"provider": "yaml"}
    _write(tmp_path / "base.yaml", doc)
    child = _write(tmp_path / "child.yaml", {"extends": "base.yaml", "tasks": {"options": {"board": "."}}})
    (line,) = _load_errors(child)
    assert "tasks.options.board: task provider 'yaml' takes no options" in line
    assert line.endswith(f"(stated in {child})")


def test_validate_checks_of_the_merged_workflow_name_the_file(tmp_path: Path) -> None:
    base = _write(tmp_path / "base.yaml", _base_doc())
    child = _write(tmp_path / "child.yaml", {"extends": "base.yaml", "modules": {"gate": {"cmd": "ls .."}}})
    code, output = _validate(child)
    assert code == 1
    assert _unwrapped(f"(stated in {child}, {base})") in output


# ------------------------------------------------------------------ prompt lookup


def _prompts_layout(tmp_path: Path) -> Path:
    doc = _base_doc()
    doc["modules"]["other"] = {"type": "agent", "requires": "llm(task)", "prompt": "prompts/other.md"}
    doc["flows"]["build"] = [{"use": "impl"}, {"use": "other"}]
    del doc["tasks"]["options"]
    _write(tmp_path / "root" / "base.yaml", doc)
    _write(tmp_path / "root" / "prompts" / "impl.md", "impl from the base")
    _write(tmp_path / "root" / "prompts" / "other.md", "other from the base")
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    _write(tmp_path / "repo" / "prompts" / "other.md", "other from the run file")
    return child


def test_a_prompt_is_read_next_to_the_run_file_else_next_to_the_base(tmp_path: Path) -> None:
    child = _prompts_layout(tmp_path)
    _write_tasks(tmp_path / "tasks.yaml")
    harness = _FakeHarness()

    outcome = asyncio.run(_engine(tmp_path, child, harness=harness).run(only_task="T-1"))

    assert outcome.ok, outcome.error
    assert [r.prompt for r in harness.calls] == ["impl from the base", "other from the run file"]
    read = read_workflow(child)
    assert read.modules["impl"].prompt_text == "impl from the base"
    assert read.modules["other"].prompt_text == "other from the run file"
    assert read.modules["impl"].prompt_file


def test_a_prompt_placeholder_may_choose_a_file_next_to_the_base(tmp_path: Path) -> None:
    doc = _base_doc()
    doc["modules"]["impl"]["prompt"] = "prompts/{{task.id}}.md"
    del doc["tasks"]["options"]
    _write(tmp_path / "root" / "base.yaml", doc)
    _write(tmp_path / "root" / "prompts" / "T-1.md", "the prompt of T-1")
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    _write_tasks(tmp_path / "tasks.yaml")
    harness = _FakeHarness()

    outcome = asyncio.run(_engine(tmp_path, child, harness=harness).run(only_task="T-1"))

    assert outcome.ok, outcome.error
    assert harness.calls[0].prompt == "the prompt of T-1"


def test_validate_reads_prompts_of_the_base_for_its_loop_check(tmp_path: Path) -> None:
    child = _prompts_layout(tmp_path)
    wf = load_workflow(child)
    assert not validate_workflow(wf, child.parent).errors


# ------------------------------------------------------------------ resume


def _resume_layout(tmp_path: Path, *, resume: str = "warn") -> tuple[Path, Path]:
    doc = {
        "name": "cfg-demo",
        "tasks": {"provider": "yaml"},
        "resume": {"on_change": resume},
        "modules": {
            "prep": {"type": "exec", "cmd": "prep-base"},
            "impl": {"type": "agent", "requires": "llm(task)", "prompt": "prompts/impl.md"},
            "gate": {"type": "exec", "cmd": "gate-base"},
        },
        "flows": {"build": [{"use": "prep"}, {"use": "impl"}, {"use": "gate"}]},
    }
    base = _write(tmp_path / "root" / "base.yaml", doc)
    _write(tmp_path / "root" / "prompts" / "impl.md", "do it")
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    return base, child


def _change(base: Path) -> None:
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["modules"]["gate"]["cmd"] = "gate-changed"
    doc["modules"]["late"] = {"type": "exec", "cmd": "late"}
    doc["flows"]["build"].append({"use": "late"})
    _write(base, doc)


def _resume(tmp_path: Path, child: Path) -> tuple[list[str], Any]:
    cmds: list[str] = []

    async def record(cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        cmds.append(cmd)
        return ExecResult(0, stdout="ok\n")

    engine = _engine(tmp_path, child)
    engine.exec_runner = record
    return cmds, asyncio.run(engine.run(only_task="T-1"))


def test_the_journal_keeps_the_merged_workflow_and_names_its_bases(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    run_id = _interrupt_after_prep(tmp_path, child)
    runs = tmp_path / "runs"
    (start,) = [e for e in EventJournal(runs / run_id).read_events() if isinstance(e, RunStartedEvent)]

    assert start.workflow_file is not None
    assert start.workflow_file.extends == [str(base)]
    copied = (runs / run_id / start.workflow_file.copy_path).read_bytes()
    assert copied == load_workflow(child).source
    assert hashlib.sha256(copied).hexdigest() == start.workflow_file.sha256
    assert b"gate-base" in copied and b"extends" not in copied
    assert not [e for e in EventJournal(runs / run_id).read_events() if isinstance(e, WorkflowChangedEvent)]

    base.unlink()
    read = read_journaled_workflow(runs, run_id)
    assert read is not None and read.valid
    assert read.modules["gate"].cmd == "gate-base"
    assert read.modules["impl"].prompt_text == "do it"


def test_a_resumed_run_uses_the_merged_workflow_it_started_with(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path, resume="stop")
    run_id = _interrupt_after_prep(tmp_path, child)
    _change(base)

    cmds, outcome = _resume(tmp_path, child)

    assert outcome.ok and outcome.resumed, outcome.error
    assert outcome.run_id == run_id
    assert cmds == ["gate-base"]  # neither the changed cmd nor the added step
    events = EventJournal(tmp_path / "runs" / run_id).read_events()
    # the run says that its files merge otherwise now; no change of configuration applies to it
    (changed,) = [e for e in events if isinstance(e, WorkflowChangedEvent)]
    assert changed.file_sha256 != changed.parsed_sha256
    assert "build/late" not in {e.node_id for e in events if isinstance(e, NodeStartedEvent)}
    starts = [e for e in events if isinstance(e, RunStartedEvent)]
    assert len({s.workflow_file.sha256 for s in starts if s.workflow_file}) == 1


def test_a_run_resumed_again_still_uses_the_workflow_it_started_with(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    run_id = _interrupt_after_prep(tmp_path, child)
    _change(base)
    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(_engine(tmp_path, child, harness=_FakeHarness(interrupt=True)).run(only_task="T-1"))

    cmds, outcome = _resume(tmp_path, child)

    assert outcome.ok and outcome.run_id == run_id, outcome.error
    assert cmds == ["gate-base"]


def test_a_changed_copy_of_the_merged_workflow_stops_the_resume(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    run_id = _interrupt_after_prep(tmp_path, child)
    (copied,) = (tmp_path / "runs" / run_id / "artifacts").glob("workflow-*.yaml")
    copied.write_text(copied.read_text(encoding="utf-8").replace("gate-base", "other"), encoding="utf-8")
    _change(base)

    with pytest.raises(RuntimeError, match="is missing or changed"):
        asyncio.run(_engine(tmp_path, child).run(only_task="T-1"))


def test_dop_plan_previews_the_workflow_the_run_started_with(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    _interrupt_after_prep(tmp_path, child)
    _change(base)

    task = _write_tasks(tmp_path / "tasks.yaml")
    report = build_plan(
        load_workflow(child),
        task=_engine(tmp_path, child)._read_task("T-1"),
        runs_dir=tmp_path / "runs",
        workflow_dir=child.parent,
    )

    assert task.is_file()
    assert [s.step_id for s in report.steps] == ["prep", "impl", "gate"]


def test_every_spelling_of_the_workflow_path_reads_the_same_workflow(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["tasks"] = {"provider": "backlog-md"}
    _write(base, doc)
    _write(child, {"extends": "../root/base.yaml", "tasks": {"options": {"board": "."}}})
    (tmp_path / "link").symlink_to(child.parent)
    dotted = child.parent / ".." / child.parent.name / child.name

    for spelled in (dotted, tmp_path / "link" / child.name):
        wf = load_workflow(spelled)
        assert wf.tasks.options["board"] == str(child.parent)
        assert wf.source == current_source(child)

    run_id = _interrupt_after_prep(tmp_path, dotted)
    read = read_journaled_workflow(tmp_path / "runs", run_id)
    assert read is not None and read.source_changed is False
    _, outcome = _resume(tmp_path, child)
    assert outcome.ok, outcome.error
    events = EventJournal(tmp_path / "runs" / run_id).read_events()
    assert not [e for e in events if isinstance(e, WorkflowChangedEvent)]


def test_dop_resume_needs_no_base(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    del doc["modules"]["impl"]
    doc["flows"]["build"] = [{"use": "prep"}, {"use": "gate"}]
    doc["modules"]["prep"] = {"type": "exec", "cmd": "true"}
    # the gate parks the run until the file `open` exists
    doc["modules"]["gate"] = {"type": "exec", "cmd": f"test -e {tmp_path}/open || exit 75", "park_on_exit": 75}
    _write(base, doc)
    repo = tmp_path / "repo"
    _write_tasks(repo / "tasks.yaml")
    args = [str(child), "--repo", str(repo), "--runs-dir", str(tmp_path / "runs")]
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (run_dir,) = [p for p in (tmp_path / "runs").iterdir() if p.is_dir()]
    assert EventJournal(run_dir).reconstruct().status == "interrupted"
    base.unlink()
    (tmp_path / "open").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _unwrapped("continuing with the merged workflow run") in _unwrapped(result.output)
    assert EventJournal(run_dir).reconstruct().status == "completed"
    # a new run still needs the base
    refused = runner.invoke(app, ["run", *args, "--only", "T-1"])
    assert refused.exit_code == 1 and _unwrapped("no workflow file at") in _unwrapped(refused.output)


def _wave_layout(tmp_path: Path) -> tuple[Path, Path]:
    base = _write(tmp_path / "root" / "base.yaml", wave_tests._data())
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    return base, child


@pytest.mark.usefixtures("pool_order")
def test_a_resumed_wave_and_its_units_use_the_merged_workflow_the_wave_started_with(tmp_path: Path) -> None:
    base, child = _wave_layout(tmp_path)
    tasks = wave_tests._tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})

    def engine_of(harness: Any, execs: Any) -> StepEngine:
        engine = wave_tests._engine(load_workflow(child), tmp_path, tasks, harness, execs)
        engine.workflow_path = child
        return engine

    class Hanging(wave_tests.FakeHarness):
        async def _run_session(self, req: Any, on_event: Any) -> Any:
            if req.env["DOP_TASK_ID"] == "T-2":
                if on_event is not None:
                    on_event({"type": "session", "session_id": "s-T-2"})
                await asyncio.sleep(3600)
            return await super()._run_session(req, on_event)

    run_id = _interrupt(engine_of(Hanging(), wave_tests.Execs()), hung="T-2", ended=("T-1",))
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["modules"]["finish"]["cmd"] = "changed-finish"
    doc["modules"]["commit"]["cmd"] = "changed-commit"
    _write(base, doc)

    execs = wave_tests.Execs()
    outcome = asyncio.run(engine_of(wave_tests.FakeHarness(), execs).run_wave())

    assert outcome.run_id == run_id and outcome.ok, outcome.error
    assert any(c.startswith("commit T-2") for c in execs.cmds())
    assert any(c.startswith("finish") for c in execs.cmds())
    assert not [c for c in execs.cmds() if c.startswith("changed")]


@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("refusal", ["wave reads", "land branch"])
def test_a_continued_wave_reports_the_refusal_of_the_workflow_it_started_with(tmp_path: Path, refusal: str) -> None:
    doc = wave_tests._data(scheduler={"land": "land", "land_branch": "wave/{{wave.id}}"})
    # `prepare` runs after the pool, so no unit reads its output
    doc["modules"]["commit"]["cmd"] = "commit {{task.id}}"
    doc["modules"]["impl"]["prompt"] = "prompts/impl.md"
    prepare, pool, finish = doc["flows"]["build"]
    doc["flows"]["build"] = [pool, prepare, finish]
    base = _write(tmp_path / "root" / "base.yaml", doc)
    prompt = _write(tmp_path / "root" / "prompts" / "impl.md", "Implement {{task.id}}")
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    tasks = wave_tests._tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})

    class Workspaces(wave_tests.FakeWorkspaceProvider):
        refused = False

        def check_branch_target(self, branch: str) -> None:
            if self.refused:
                raise RuntimeError("integration branch is checked out in the base checkout")

    workspace = Workspaces(tmp_path / "lanes", shared=False)

    def engine_of(harness: Any, execs: Any) -> StepEngine:
        engine = wave_tests._engine(load_workflow(child), tmp_path, tasks, harness, execs, workspace=workspace)
        engine.workflow_path = child
        return engine

    class Hanging(wave_tests.FakeHarness):
        async def _run_session(self, req: Any, on_event: Any) -> Any:
            if req.env["DOP_TASK_ID"] == "T-2":
                if on_event is not None:
                    on_event({"type": "session", "session_id": "s-T-2"})
                await asyncio.sleep(3600)
            return await super()._run_session(req, on_event)

    run_id = _interrupt(engine_of(Hanging(), wave_tests.Execs()), hung="T-2", ended=("T-1",))
    changed = yaml.safe_load(base.read_text(encoding="utf-8"))
    changed["modules"]["finish"]["cmd"] = "changed-finish"
    if refusal == "wave reads":
        # the changed files run `prepare` before the pool, so only the journaled workflow refuses
        # the prompt on disk that reads its output
        changed["flows"]["build"] = [prepare, pool, finish]
        _write(prompt, "Implement {{task.id}} {{prep.note}}")
        message = "prep.note"
    else:
        workspace.refused = True
        message = "checked out in the base checkout"
    _write(base, changed)

    execs = wave_tests.Execs()
    with pytest.raises(WaveRefused, match=message):
        asyncio.run(engine_of(wave_tests.FakeHarness(), execs).run_wave(resume=True))
    assert execs.cmds() == []
    assert EventJournal(tmp_path / "runs" / run_id).reconstruct().status == "interrupted"


def test_a_resumed_run_reads_the_board_of_the_workflow_it_started_with(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["tasks"] = {"provider": "backlog-md", "options": {"board": "first"}}
    doc["modules"]["gate"]["cmd"] = "gate {{task.title}}"
    _write(base, doc)
    run_id = _interrupt_after_prep(tmp_path, child)
    doc["tasks"]["options"]["board"] = "second"
    _write(base, doc)

    cmds: list[str] = []

    async def record(cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
        cmds.append(cmd)
        return ExecResult(0, stdout="ok\n")

    def board_of(spec: Any) -> Any:
        return _fake_tasks({"title": f"on-{Path(spec.tasks.options['board']).name}"})

    wf = load_workflow(child)
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=board_of(wf),  # the board the files name now
        tasks_for=board_of,
        workflow_dir=child.parent,
        workflow_path=child,
        installed_harnesses=["claude"],
        harness_factory=lambda _name: _FakeHarness(),
        exec_runner=record,
        land=False,
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))

    assert outcome.ok and outcome.run_id == run_id, outcome.error
    (gate,) = cmds
    assert "on-first" in gate


@pytest.mark.usefixtures("pool_order")
def test_a_continued_wave_admits_tasks_by_the_intake_of_the_workflow_it_started_with(tmp_path: Path) -> None:
    doc = wave_tests._data()
    doc["intake"] = {"exclude_labels": ["later"]}
    doc["flows"]["build"][1]["intake"] = "live"
    base = _write(tmp_path / "root" / "base.yaml", doc)
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    tasks = wave_tests._tasks(
        tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "labels": ["later"]}
    )

    def engine_of(harness: Any, execs: Any) -> StepEngine:
        engine = wave_tests._engine(load_workflow(child), tmp_path, tasks, harness, execs)
        engine.workflow_path = child
        return engine

    class Hanging(wave_tests.FakeHarness):
        async def _run_session(self, req: Any, on_event: Any) -> Any:
            if req.env["DOP_TASK_ID"] == "T-2":
                if on_event is not None:
                    on_event({"type": "session", "session_id": "s-T-2"})
                await asyncio.sleep(3600)
            return await super()._run_session(req, on_event)

    run_id = _interrupt(engine_of(Hanging(), wave_tests.Execs()), hung="T-2", ended=("T-1",))
    doc["intake"] = {"exclude_labels": []}
    _write(base, doc)

    execs = wave_tests.Execs()
    outcome = asyncio.run(engine_of(wave_tests.FakeHarness(), execs).run_wave())

    assert outcome.run_id == run_id and outcome.ok, outcome.error
    assert any(c.startswith("commit T-2") for c in execs.cmds())
    assert not [c for c in execs.cmds() if "T-3" in c]


def test_dop_wave_commands_read_the_workflow_the_running_wave_started_with(tmp_path: Path) -> None:
    base, child = _resume_layout(tmp_path)
    run_id = _interrupt_after_prep(tmp_path, child)
    _change(base)

    path, wf = _wave_workflow(EventJournal(tmp_path / "runs" / run_id), None)

    assert path == child
    assert wf.modules["gate"].cmd == "gate-base"


def test_a_task_value_in_a_prompt_path_is_never_expanded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOP_SECRET", "top-secret")
    doc = _base_doc()
    doc["modules"]["impl"]["prompt"] = "do {{task.title}}"
    del doc["tasks"]["options"]
    _write(tmp_path / "base.yaml", doc)
    child = _write(tmp_path / "child.yaml", {"extends": "base.yaml"})
    _write_tasks(tmp_path / "tasks.yaml")
    harness = _FakeHarness()
    engine = _engine(tmp_path, child, harness=harness)
    engine.tasks = _fake_tasks({"id": "T-1", "title": "$DOP_SECRET/x.md"})

    outcome = asyncio.run(engine.run(only_task="T-1"))

    assert outcome.ok, outcome.error
    assert harness.calls[0].prompt == "do $DOP_SECRET/x.md"


# ------------------------------------------------------------------ editor schema


def test_the_published_schema_declares_extends_and_asks_nothing_else_of_such_a_file() -> None:
    schema = json_schema("workflow")
    assert schema["properties"]["extends"]["type"] == "string"
    assert schema["if"] == {"required": ["extends"]}
    assert schema["else"]["required"] == ["name", "modules", "flows"]
    assert "required" not in schema


# ------------------------------------------------------------------ unfinished runs of an edited file


def _park_until(flag: Path) -> dict[str, Any]:
    """An exec module that parks its run until `flag` exists, and fails it while `<flag>-fail` does."""
    return {"type": "exec", "cmd": f"test ! -e {flag}-fail && {{ test -e {flag} || exit 75; }}", "park_on_exit": 75}


def _pool_doc(tmp_path: Path, name: str = "w") -> dict[str, Any]:
    """A wave workflow that parks before its pool until `before` exists and in each unit until
    `inside` does."""
    return {
        "name": name,
        "entry": "build",
        "scheduler": {"land": "land"},
        "tasks": {"provider": "yaml", "transitions": {"landed": {"to": "done"}, "failure": {"to": "blocked"}}},
        "modules": {
            "before": _park_until(tmp_path / "before"),
            "inside": _park_until(tmp_path / "inside"),
            "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "true"},
        },
        "flows": {
            "build": [{"use": "before"}, {"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
            "unit": [{"use": "inside"}],
            "land": [{"use": "merge"}],
        },
    }


def _single_doc(tmp_path: Path) -> dict[str, Any]:
    return {
        "name": "w",
        "entry": "build",
        "tasks": {"provider": "yaml", "transitions": {"success": {"to": "done"}}},
        "modules": {"inside": _park_until(tmp_path / "inside")},
        "flows": {"build": [{"use": "inside"}]},
    }


def _edit(path: Path, change: str) -> None:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    if change in ("rename", "rename+pool", "rename-pool"):
        doc["name"] = "w2"
    if change in ("remove pool", "rename-pool"):
        doc["flows"]["build"] = [s for s in doc["flows"]["build"] if s.get("type") != "pool"]
        del doc["flows"]["unit"]
    if change in ("add pool", "rename+pool"):
        doc["scheduler"] = {"land": "land"}
        doc["modules"]["merge"] = {"type": "exec", "access": "base-write", "lock": "base", "cmd": "true"}
        doc["flows"]["land"] = [{"use": "merge"}]
        doc["flows"]["unit"] = [{"use": "inside"}]
        doc["flows"]["build"] = [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}]
    _write(path, doc)


def _layout(tmp_path: Path, doc: dict[str, Any], *ids: str) -> tuple[Path, Path, list[str]]:
    """A base holding `doc`, the run file extending it, and the options of `dop run` and `resume`."""
    base = _write(tmp_path / "root" / "base.yaml", doc)
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    _write_tasks(tmp_path / "repo" / "tasks.yaml", *({"id": i} for i in ids or ("T-1",)))
    repo = tmp_path / "repo"
    return base, child, [str(child), "--repo", str(repo), "--runs-dir", str(tmp_path / "runs")]


def _runs(tmp_path: Path) -> dict[str, str]:
    """Status of every run, by its task, `wave` for a wave run."""
    found: dict[str, str] = {}
    for run_dir in sorted((tmp_path / "runs").iterdir()):
        if (run_dir / "events.jsonl").is_file():
            state = EventJournal(run_dir).reconstruct()
            found[f"{'wave' if state.wave_units is not None else state.only_task}@{run_dir.name}"] = state.status
    return found


def _statuses(tmp_path: Path) -> list[tuple[str, str]]:
    return sorted((key.split("@")[0], status) for key, status in _runs(tmp_path).items())


def _events_of(tmp_path: Path, run_id: str) -> str:
    return (tmp_path / "runs" / run_id / "events.jsonl").read_text(encoding="utf-8")


def _run_of(tmp_path: Path, key: str) -> list[str]:
    """Ids of the runs of the task `key`, or of the wave runs for `wave`, in the order they started."""
    return [j.run_id for j in list_run_journals(tmp_path / "runs") if f"{key}@{j.run_id}" in _runs(tmp_path)]


def _open(tmp_path: Path) -> None:
    (tmp_path / "before").touch()
    (tmp_path / "inside").touch()


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("change", ["remove pool", "rename", "rename-pool"])
@pytest.mark.parametrize("stopped", ["before the pool", "inside the pool"])
def test_dop_resume_continues_an_interrupted_wave_of_an_edited_file_as_a_wave(
    tmp_path: Path, change: str, stopped: str
) -> None:
    base, _child, args = _layout(tmp_path, _pool_doc(tmp_path))
    if stopped == "inside the pool":
        (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    started = _runs(tmp_path)
    assert set(started.values()) == {"interrupted"}, started
    _edit(base, change)
    _open(tmp_path)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    # the wave and its unit run go on; no run is new, and none ran outside the wave
    assert set(_runs(tmp_path)) >= set(started)
    assert _statuses(tmp_path) == [("T-1", "completed"), ("wave", "completed")], result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("change", ["remove pool", "rename", "rename-pool"])
def test_dop_resume_continues_a_failed_wave_of_an_edited_file(tmp_path: Path, change: str) -> None:
    base, _child, args = _layout(tmp_path, _pool_doc(tmp_path))
    (tmp_path / "before-fail").touch()
    runner.invoke(app, ["run", *args])
    assert _statuses(tmp_path) == [("wave", "failed")]
    _edit(base, change)
    (tmp_path / "before-fail").unlink()
    _open(tmp_path)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _statuses(tmp_path) == [("T-1", "completed"), ("wave", "completed")], result.output


@pytest.mark.parametrize("change", ["rename", "add pool", "rename+pool"])
@pytest.mark.parametrize("only", [["--only", "T-1"], []], ids=["single", "scheduler"])
def test_dop_resume_continues_an_interrupted_run_of_an_edited_file(
    tmp_path: Path, change: str, only: list[str]
) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path))
    runner.invoke(app, ["run", *args, *only])
    started = _runs(tmp_path)
    assert list(started.values()) == ["interrupted"], started
    _edit(base, change)
    _open(tmp_path)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _runs(tmp_path) == {key: "completed" for key in started}, result.output


@pytest.mark.parametrize("opened", [False, True], ids=["parks", "passes"])
@pytest.mark.parametrize("only", [["--only", "T-2"], []], ids=["single", "scheduler"])
def test_dop_run_on_a_renamed_file_starts_a_new_run_and_dop_resume_continues_all(
    tmp_path: Path, only: list[str], opened: bool
) -> None:
    base, child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (first,) = _runs(tmp_path)
    run_id = first.split("@")[1]
    _edit(base, "rename")
    if opened:
        _open(tmp_path)
    before = _events_of(tmp_path, run_id)

    result = runner.invoke(app, ["run", *args, *only])

    assert _unwrapped(f"run {run_id}") in _unwrapped(result.output)
    assert _unwrapped(f"dop resume {child} continues it") in _unwrapped(result.output), result.output
    assert ("T-2", "completed" if opened else "interrupted") in _statuses(tmp_path)
    assert _events_of(tmp_path, run_id) == before  # left to dop resume
    _open(tmp_path)

    resumed = runner.invoke(app, ["resume", *args])

    assert resumed.exit_code == 0, resumed.output
    assert set(_runs(tmp_path).values()) == {"completed"}, resumed.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_run_with_a_pool_added_starts_a_wave_and_says_that_a_run_waits(tmp_path: Path) -> None:
    base, child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (first,) = _runs(tmp_path)
    _edit(base, "add pool")
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["run", *args, "--only", "T-2"])

    assert result.exit_code == 0, result.output
    assert _unwrapped(f"dop resume {child} continues it") in _unwrapped(result.output), result.output
    assert _runs(tmp_path)[first] == "interrupted"
    assert ("wave", "completed") in _statuses(tmp_path)

    resumed = runner.invoke(app, ["resume", *args])
    assert resumed.exit_code == 0, resumed.output
    assert _runs(tmp_path)[first] == "completed", resumed.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_run_with_the_pool_removed_leaves_the_wave_and_its_unit_runs_to_dop_resume(tmp_path: Path) -> None:
    base, child, args = _layout(tmp_path, _pool_doc(tmp_path), "T-1")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    started = _runs(tmp_path)
    _edit(base, "remove pool")
    _open(tmp_path)

    result = runner.invoke(app, ["run", *args])

    assert _unwrapped(f"dop resume {child} continues it") in _unwrapped(result.output), result.output
    assert {key: _runs(tmp_path)[key] for key in started} == started, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("failed", [False, True], ids=["interrupted", "failed"])
def test_dop_run_on_a_renamed_wave_file_refuses_and_names_dop_resume(tmp_path: Path, failed: bool) -> None:
    base, _child, args = _layout(tmp_path, _pool_doc(tmp_path))
    if failed:
        (tmp_path / "before-fail").touch()
    runner.invoke(app, ["run", *args])
    started = _runs(tmp_path)
    _edit(base, "rename")

    result = runner.invoke(app, ["run", *args])

    assert result.exit_code == 1, result.output
    assert "dopresume" in _unwrapped(result.output), result.output
    assert "onlythatworkflow" not in _unwrapped(result.output)
    assert _runs(tmp_path) == started


def test_another_file_of_the_same_name_does_not_continue_a_run_of_an_extends_file(tmp_path: Path) -> None:
    _base, child, args = _layout(tmp_path, _single_doc(tmp_path))
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    started = _runs(tmp_path)
    other = _write(child.parent / "other.yaml", {"extends": "../root/base.yaml"})
    _open(tmp_path)

    result = runner.invoke(app, ["resume", str(other), *args[1:]])

    assert result.exit_code == 0, result.output
    assert _runs(tmp_path) == started, result.output


def _planned(tmp_path: Path, child: Path) -> Any:
    return build_plan(
        load_workflow(child),
        task=Task(id="T-1", title="T-1"),
        runs_dir=tmp_path / "runs",
        workflow_dir=child.parent,
        workflow_path=child,
    )


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_plan_previews_no_unit_run_once_the_pool_is_removed(tmp_path: Path) -> None:
    base, child, args = _layout(tmp_path, _pool_doc(tmp_path))
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    assert _statuses(tmp_path) == [("T-1", "interrupted"), ("wave", "interrupted")]
    _edit(base, "remove pool")

    plan = _planned(tmp_path, child)

    assert plan.resume_run_id is None  # the unit run is its wave's to continue
    assert [s.step_id for s in plan.steps] == ["before", "merge"]  # the file as it is now: no pool


def test_dop_plan_previews_no_run_outside_a_wave_once_a_pool_is_added(tmp_path: Path) -> None:
    base, child, args = _layout(tmp_path, _single_doc(tmp_path))
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    assert _statuses(tmp_path) == [("T-1", "interrupted")]
    _edit(base, "add pool")

    plan = _planned(tmp_path, child)

    assert plan.resume_run_id is None  # dop run starts a wave and leaves the run to dop resume
    assert "lanes" in [s.step_id for s in plan.steps]


# ------------------------------------------------------------------ unfinished runs of both modes


def _single_run_then_pool(
    tmp_path: Path, *, before: str | None = None, after: bool = False, single_doc: dict[str, Any] | None = None
) -> tuple[Path, list[str], str]:
    """A parked run of T-1 outside a wave, then the pool added to the base; units of the wave park
    until `inside2` exists, the run of T-1 until `inside` does. With `after`, the wave parks after
    its pool until `after` exists."""
    base, _child, args = _layout(tmp_path, single_doc or _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (single,) = _run_of(tmp_path, "T-1")
    pool = _pool_doc(tmp_path)
    pool["modules"]["inside"] = _park_until(tmp_path / "inside2")
    if before is not None:
        pool["modules"]["before"]["cmd"] = before
    if after:
        pool["modules"]["after"] = _park_until(tmp_path / "after")
        pool["flows"]["build"].append({"use": "after"})
    _write(base, pool)
    return base, args, single


def _repair(tmp_path: Path) -> None:
    (tmp_path / "before-fail").unlink(missing_ok=True)
    (tmp_path / "before").touch()
    (tmp_path / "inside2").touch()


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("wave", ["interrupted", "failed"])
def test_dop_resume_continues_the_wave_and_then_the_run_outside_it(tmp_path: Path, wave: str) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    if wave == "failed":
        (tmp_path / "before-fail").touch()
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    assert ("wave", wave) in _statuses(tmp_path)
    _repair(tmp_path)
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert set(_runs(tmp_path).values()) == {"completed"}, result.output
    assert result.output.index("wave run") < result.output.index(f"run {single}"), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_run_that_parks_again_does_not_keep_dop_resume_from_the_wave(tmp_path: Path) -> None:
    _base, args, _single = _single_run_then_pool(tmp_path)
    (tmp_path / "before-fail").touch()
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    _repair(tmp_path)

    result = runner.invoke(app, ["resume", *args, "--order", "board"])

    assert _statuses(tmp_path) == [("T-1", "interrupted"), ("T-2", "completed"), ("wave", "completed")], result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_wave_that_parks_again_does_not_keep_dop_resume_from_the_run_outside_it(tmp_path: Path) -> None:
    _base, args, _single = _single_run_then_pool(tmp_path)
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 1, result.output  # the wave parked
    assert _statuses(tmp_path) == [("T-1", "completed"), ("wave", "interrupted")], result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_soft_stop_during_the_wave_leaves_the_runs_outside_it_and_names_them(tmp_path: Path) -> None:
    # the step before the pool asks for a soft stop, as `dop stop` does, while the flag `stop` exists
    stop = f"{sys.executable} -m dopflow stop --runs-dir {tmp_path / 'runs'}"
    cmd = f"test -e {tmp_path}/before || exit 75; test ! -e {tmp_path}/stop || {stop}"
    _base, args, single = _single_run_then_pool(tmp_path, before=cmd)
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    _repair(tmp_path)
    (tmp_path / "inside").touch()
    (tmp_path / "stop").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert ("wave", "completed") in _statuses(tmp_path), result.output
    assert _events_of(tmp_path, single) == before, result.output
    assert _unwrapped(f"run {single} of T-1 is still unfinished") in _unwrapped(result.output), result.output


# ------------------------------------------------------------------ runs dop resume leaves


@pytest.mark.parametrize("damaged", [["T-2"], ["T-1", "T-2"]], ids=["one", "all"])
def test_a_damaged_copy_of_one_run_leaves_the_others_to_dop_resume(tmp_path: Path, damaged: list[str]) -> None:
    _base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    broken = {task: _run_of(tmp_path, task)[0] for task in damaged}
    for run_id in broken.values():
        shutil.rmtree(tmp_path / "runs" / run_id / "artifacts")
    _open(tmp_path)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 1, result.output
    assert _statuses(tmp_path) == [
        (task, "interrupted" if task in damaged else "completed") for task in ("T-1", "T-2")
    ], result.output
    for run_id in broken.values():
        assert _unwrapped(f"dop close {run_id}") in _unwrapped(result.output), result.output


def test_dop_run_says_nothing_of_a_run_another_process_runs(tmp_path: Path) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (live,) = _run_of(tmp_path, "T-1")
    _edit(base, "rename")
    _open(tmp_path)

    with run_lock(tmp_path / "runs", live):
        result = runner.invoke(app, ["run", *args, "--only", "T-2"])

    assert result.exit_code == 0, result.output
    assert live not in _unwrapped(result.output), result.output


def test_dop_resume_names_an_older_run_of_a_task_and_never_runs_it_after_a_later_one_completed(
    tmp_path: Path,
) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (old,) = _run_of(tmp_path, "T-1")
    _edit(base, "rename")
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _old, new = _run_of(tmp_path, "T-1")
    _open(tmp_path)
    before = _events_of(tmp_path, old)

    first = runner.invoke(app, ["resume", *args])
    second = runner.invoke(app, ["resume", *args])

    for result in (first, second):
        assert result.exit_code == 0, result.output
        assert _unwrapped(f"run {new} completed T-1 after it") in _unwrapped(result.output), result.output
        assert _unwrapped(f"dop close {old}") in _unwrapped(result.output), result.output
    assert _events_of(tmp_path, old) == before
    assert EventJournal(tmp_path / "runs" / new).reconstruct().status == "completed"


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_does_not_run_a_task_again_that_a_later_wave_completed(tmp_path: Path) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    _repair(tmp_path)
    runner.invoke(app, ["run", *args])
    assert ("wave", "completed") in _statuses(tmp_path)
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert _events_of(tmp_path, single) == before, result.output
    assert _unwrapped(f"dop close {single}") in _unwrapped(result.output), result.output

# ------------------------------------------------------------------ which run dop resume may continue


def _ready(tmp_path: Path) -> None:
    """A person sets both tasks back to ready, so the next run takes them."""
    _write_tasks(tmp_path / "repo" / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})


def _waits_for(run_id: str, wave: str) -> str:
    return _unwrapped(f"run {run_id} of T-1 is still unfinished and waits for wave run {wave}")


def _unit_runs_of(tmp_path: Path, task: str, wave: str) -> list[str]:
    return [r for r in _run_of(tmp_path, task) if EventJournal(tmp_path / "runs" / r).reconstruct().wave_run == wave]


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize(
    ("unit", "wave_end"),
    [("open", "interrupted"), ("completed", "interrupted"), ("completed", "failed")],
    ids=["open unit run", "completed unit run", "failed wave"],
)
def test_dop_resume_leaves_a_run_whose_task_an_unfinished_wave_has_a_unit_run_of(
    tmp_path: Path, unit: str, wave_end: str
) -> None:
    _base, args, single = _single_run_then_pool(tmp_path, after=unit == "completed")
    _ready(tmp_path)
    (tmp_path / "before").touch()
    if unit == "completed":
        (tmp_path / "inside2").touch()
    if wave_end == "failed":
        (tmp_path / "after-fail").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _unit_runs_of(tmp_path, "T-1", wave)
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().status == (
        "interrupted" if unit == "open" else "completed"
    )
    (tmp_path / "inside").touch()  # the run outside the wave would pass now
    before = _events_of(tmp_path, single)

    for result in (runner.invoke(app, ["resume", *args]), runner.invoke(app, ["resume", *args])):
        assert _events_of(tmp_path, single) == before, result.output
        assert _waits_for(single, wave) in _unwrapped(result.output), result.output
        assert "scheduler stopped" not in result.output, result.output  # no lanes part for it
    assert unfinished_merged_workflow(tmp_path / "runs", Path(args[0]), wave=False) is None


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_takes_no_lanes_part_for_a_run_its_wave_just_overtook(tmp_path: Path) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    _open(tmp_path)
    (tmp_path / "inside2").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert _events_of(tmp_path, single) == before, result.output
    assert "scheduler stopped" not in result.output, result.output
    assert _unwrapped(f"dop close {single}") in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_continues_a_waiting_run_once_its_wave_ended_without_the_task(tmp_path: Path) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (tmp_path / "inside").touch()
    (tmp_path / "inside2-fail").touch()  # the unit runs of the wave fail

    result = runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert EventJournal(tmp_path / "runs" / single).reconstruct().status == "completed", result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_unit_run_overtakes_a_run_only_once_its_wave_run_completed(tmp_path: Path) -> None:
    _base, args, single = _single_run_then_pool(tmp_path, after=True)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    (tmp_path / "inside2").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _unit_runs_of(tmp_path, "T-1", wave)
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().status == "completed"
    assert runner.invoke(app, ["close", wave, "--runs-dir", str(tmp_path / "runs")]).exit_code == 0
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / single).reconstruct().status == "completed", result.output


def _group_pool(tmp_path: Path, by: str, *mates: str) -> str:
    """Group `T-1` and `mates` into one wave unit and set them ready; the unit's id."""
    base = tmp_path / "root" / "base.yaml"
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["units"] = {"by": by, **({"label_prefix": "unit:"} if by == "label" else {})}
    _write(base, doc)
    group: dict[str, Any] = {"parent_id": "P"} if by == "parent" else {"labels": ["unit:P"]}
    _write_tasks(tmp_path / "repo" / "tasks.yaml", *({"id": t, **group} for t in ("T-1", *mates)))
    return "P" if by == "parent" else "unit:P"


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("mates", [[], ["T-2"]], ids=["single-task unit", "multi-task unit"])
@pytest.mark.parametrize("by", ["parent", "label"])
def test_dop_resume_does_not_run_a_task_again_that_a_later_wave_unit_completed(
    tmp_path: Path, by: str, mates: list[str]
) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    unit = _group_pool(tmp_path, by, *mates)
    _repair(tmp_path)
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed"
    (unit_run,) = _unit_runs_of(tmp_path, unit, wave)
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert _events_of(tmp_path, single) == before, result.output
    assert _unwrapped(f"run {unit_run} completed T-1 after it") in _unwrapped(result.output), result.output
    assert _unwrapped(f"dop close {single}") in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("by", ["parent", "label"])
def test_a_unit_run_of_a_unit_overtakes_only_once_its_wave_run_completed(tmp_path: Path, by: str) -> None:
    _base, args, single = _single_run_then_pool(tmp_path, after=True)
    unit = _group_pool(tmp_path, by, "T-2")
    (tmp_path / "before").touch()
    (tmp_path / "inside2").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _unit_runs_of(tmp_path, unit, wave)
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().passed_tasks == ["T-1", "T-2"]
    old = EventJournal(tmp_path / "runs" / single)
    assert overtaking_run(tmp_path / "runs", old) is None

    (tmp_path / "after").touch()
    runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed"
    assert overtaking_run(tmp_path / "runs", old) == unit_run


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("wave", ["completed", "unfinished"])
def test_a_unit_run_neither_overtakes_nor_holds_a_task_its_split_left_out(tmp_path: Path, wave: str) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    base = tmp_path / "root" / "base.yaml"
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    plan = {"packages": [{"tasks": ["T-2"], "reason": "r"}], "left_out": [{"task": "T-1", "reason": "r"}]}
    doc["modules"]["split"] = {
        "type": "exec",
        "access": "read-only",
        "cmd": f"printf %s {shlex.quote(json.dumps({'unit.packages': plan}))}",
        "outputs": ["unit.packages"],
    }
    doc["flows"]["build"][-1]["split"] = "split"
    if wave == "unfinished":
        doc["modules"]["after"] = _park_until(tmp_path / "after")
        doc["flows"]["build"].append({"use": "after"})
    _write(base, doc)
    _repair(tmp_path)
    runner.invoke(app, ["run", *args])
    (wave_run,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave_run).reconstruct().status == (
        "completed" if wave == "completed" else "interrupted"
    )
    (unit_run,) = _unit_runs_of(tmp_path, "P", wave_run)
    state = EventJournal(tmp_path / "runs" / unit_run).reconstruct()
    assert state.status == "completed" and state.passed_tasks == ["T-2"]

    old = EventJournal(tmp_path / "runs" / single)
    assert overtaking_run(tmp_path / "runs", old) is None
    assert run_hold(tmp_path / "runs", old, resume=True) is None


def _fail_t2_until_t2ok(tmp_path: Path, base: Path, *, land_per: str | None = None, after: bool = False) -> None:
    """The pass of `T-2` fails while `t2ok` does not exist."""
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    cmd = f"test {{{{task.id}}}} != T-2 || test -e {tmp_path}/t2ok"
    doc["modules"]["inside"] = {"type": "exec", "cmd": cmd}
    if land_per is not None:
        doc["flows"]["build"][1]["land_per"] = land_per
    if after:
        doc["modules"]["after"] = _park_until(tmp_path / "after")
        doc["flows"]["build"].append({"use": "after"})
    _write(base, doc)


def _ready_blocked(tmp_path: Path) -> None:
    """A person sets the failed tasks back to ready."""
    board = tmp_path / "repo" / "tasks.yaml"
    board.write_text(board.read_text(encoding="utf-8").replace("status: blocked", "status: ready"), encoding="utf-8")


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("wave", ["completed", "unfinished"])
def test_a_task_a_later_unit_run_lands_from_the_kept_lane_is_not_run_again(tmp_path: Path, wave: str) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    _fail_t2_until_t2ok(tmp_path, base, after=wave == "unfinished")
    (tmp_path / "before").touch()
    (tmp_path / "after").touch()
    runner.invoke(app, ["run", *args])  # T-1 passes, T-2 fails, the unit does not land
    _ready_blocked(tmp_path)
    (tmp_path / "t2ok").touch()
    (tmp_path / "after").unlink()
    runner.invoke(app, ["run", *args])  # lands T-2 and the kept T-1, unless it parks after the pool
    unit = EventJournal(tmp_path / "runs" / _run_of(tmp_path, "P")[-1]).reconstruct()
    assert unit.passed_tasks == ["T-2"] and "T-1" in unit.landed_tasks
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert _events_of(tmp_path, single) == before, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("wave", ["completed", "unfinished"])
def test_a_task_landed_by_a_unit_run_that_failed_afterwards_is_not_run_again(tmp_path: Path, wave: str) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    _fail_t2_until_t2ok(tmp_path, base, land_per="task", after=wave == "unfinished")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 lands, T-2 fails
    unit = EventJournal(tmp_path / "runs" / _run_of(tmp_path, "P")[-1]).reconstruct()
    assert (unit.status, unit.landed_tasks) == ("failed", ["T-1"])
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert _events_of(tmp_path, single) == before, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("wave", ["completed", "unfinished"])
def test_a_task_landed_by_a_unit_run_that_parked_afterwards_is_not_run_again(tmp_path: Path, wave: str) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    park = json.dumps({"task.park": {"reason": "r", "kind": "question"}})
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} != T-2 || printf %s {shlex.quote(park)}",
        "outputs": ["task.park"],
    }
    doc["flows"]["build"][1]["land_per"] = "task"
    doc["tasks"]["transitions"]["parked"] = {"to": "blocked"}
    if wave == "unfinished":
        doc["modules"]["after"] = _park_until(tmp_path / "after")
        doc["flows"]["build"].append({"use": "after"})
    _write(base, doc)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 lands, T-2 parks
    (wave_run,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave_run).reconstruct().status == (
        "completed" if wave == "completed" else "interrupted"
    )
    (unit_run,) = _unit_runs_of(tmp_path, "P", wave_run)
    unit = EventJournal(tmp_path / "runs" / unit_run).reconstruct()
    assert (unit.status, unit.landed_tasks) == ("parked", ["T-1"])
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert _events_of(tmp_path, single) == before, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize(
    ("other", "land"),
    [(True, True), (False, True), (False, False)],
    ids=["another unit lands", "the closed unit alone", "land flow skipped"],
)
def test_a_closed_unit_run_overtakes_what_it_landed_once_the_wave_landed(
    tmp_path: Path, other: bool, land: bool
) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    if other:
        _write_tasks(
            tmp_path / "repo" / "tasks.yaml",
            {"id": "T-1", "parent_id": "P"},
            {"id": "T-2", "parent_id": "P"},
            {"id": "T-3"},
        )
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    cmd = "test {{task.id}} != T-2 || exit 75"
    doc["modules"]["inside"] = {"type": "exec", "cmd": cmd, "park_on_exit": 75}
    doc["flows"]["build"][1]["land_per"] = "task"
    _write(base, doc)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 lands, T-2 parks
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _unit_runs_of(tmp_path, "P", wave)
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output
    old = EventJournal(tmp_path / "runs" / single)
    hold = run_hold(tmp_path / "runs", old, resume=True)
    assert hold is not None and (hold.run_id, hold.overtaken) == (wave, False)
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    if not land:
        runner.invoke(app, ["run", *args, "--no-land"])  # continues the wave
    result = runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert (_events_of(tmp_path, single) == before) is land, result.output
    assert ("land_skipped" in _events_of(tmp_path, wave)) is not land
    if land:
        assert _unwrapped(f"run {unit_run} completed T-1 after it") in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_task_a_failed_unit_run_passed_but_never_landed_is_not_overtaken(tmp_path: Path) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    _fail_t2_until_t2ok(tmp_path, base)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 passes, T-2 fails, the unit does not land
    (wave,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed"
    unit = EventJournal(tmp_path / "runs" / _run_of(tmp_path, "P")[-1]).reconstruct()
    assert (unit.status, unit.passed_tasks, unit.landed_tasks) == ("failed", ["T-1"], [])

    assert run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / single), resume=True) is None


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("by", ["parent", "label"])
def test_an_open_unit_run_of_one_child_holds_it(tmp_path: Path, by: str) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    unit = _group_pool(tmp_path, by)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _unit_runs_of(tmp_path, unit, wave)
    state = EventJournal(tmp_path / "runs" / unit_run).reconstruct()
    assert (state.status, state.unit_tasks, state.passed_tasks) == ("interrupted", None, [])

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / single), resume=True)

    assert hold is not None and (hold.run_id, hold.overtaken) == (wave, False)


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_an_open_unit_run_holds_the_tasks_on_its_kept_lane(tmp_path: Path) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    _fail_t2_until_t2ok(tmp_path, base)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 passes, T-2 fails, the unit does not land
    _ready_blocked(tmp_path)
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["modules"]["inside"] = _park_until(tmp_path / "again")
    _write(base, doc)
    runner.invoke(app, ["run", *args])  # parks in T-2
    wave = _run_of(tmp_path, "wave")[-1]
    (unit_run,) = _unit_runs_of(tmp_path, "P", wave)
    state = EventJournal(tmp_path / "runs" / unit_run).reconstruct()
    assert state.status == "interrupted" and "T-1" not in [*(state.unit_tasks or []), *state.passed_tasks]

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / single), resume=True)

    assert hold is not None and (hold.run_id, hold.overtaken) == (wave, False)


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_run_hold_reads_the_kept_lanes_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base, args, single = _single_run_then_pool(tmp_path, after=True)
    _write_tasks(tmp_path / "repo" / "tasks.yaml", {"id": "T-1", "status": "blocked"}, {"id": "T-2"}, {"id": "T-3"})
    (tmp_path / "before").touch()
    (tmp_path / "inside2").touch()
    runner.invoke(app, ["run", *args])  # both units complete, the wave parks after its pool
    (wave,) = _run_of(tmp_path, "wave")
    assert len(_unit_runs_of(tmp_path, "T-2", wave) + _unit_runs_of(tmp_path, "T-3", wave)) == 2
    calls: list[Path] = []

    def counted(runs_dir: Path, **kwargs: Any) -> dict[str, list[str]]:
        calls.append(runs_dir)
        return kept_lane_tasks(runs_dir, **kwargs)

    monkeypatch.setattr("dopflow.journal.kept_lane_tasks", counted)

    assert run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / single), resume=True) is None
    assert len(calls) == 1


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("mates", [[], ["T-2"]], ids=["single-task unit", "multi-task unit"])
@pytest.mark.parametrize("by", ["parent", "label"])
def test_dop_resume_waits_while_an_unfinished_wave_has_the_task_in_a_unit(
    tmp_path: Path, by: str, mates: list[str]
) -> None:
    _base, args, single = _single_run_then_pool(tmp_path, after=True)
    _group_pool(tmp_path, by, *mates)
    (tmp_path / "before").touch()
    (tmp_path / "inside2").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert _events_of(tmp_path, single) == before, result.output
    assert _waits_for(single, wave) in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_signal_during_the_wave_ends_the_whole_resume(tmp_path: Path) -> None:
    # the step before the pool sends dopflow SIGTERM while the flag `signal` exists
    kill = f"test ! -e {tmp_path}/signal || {{ kill -TERM $PPID; sleep 60; }}"
    _base, args, single = _single_run_then_pool(tmp_path, before=f"test -e {tmp_path}/before || exit 75; {kill}")
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    _repair(tmp_path)
    (tmp_path / "inside").touch()
    (tmp_path / "signal").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 130, result.output
    assert _events_of(tmp_path, single) == before, result.output


@pytest.mark.parametrize("command", [["run", "--only", "T-1"], ["run"]], ids=["single", "scheduler"])
def test_dop_run_plan_and_resume_leave_an_overtaken_run_of_a_file_with_the_old_name_again(
    tmp_path: Path, command: list[str]
) -> None:
    base, child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (old,) = _run_of(tmp_path, "T-1")
    _edit(base, "rename")
    (tmp_path / "inside").touch()
    _ready(tmp_path)
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _old, new = _run_of(tmp_path, "T-1")
    assert EventJournal(tmp_path / "runs" / new).reconstruct().status == "completed"
    _write(base, _single_doc(tmp_path))
    _ready(tmp_path)
    before = _events_of(tmp_path, old)

    assert _planned(tmp_path, child).resume_run_id is None
    assert unfinished_merged_workflow(tmp_path / "runs", child, wave=False) is None
    result = runner.invoke(app, [command[0], *args, *command[1:]])

    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, old) == before, result.output
    assert len(_run_of(tmp_path, "T-1")) == 3, result.output  # a new run does the task

    named = runner.invoke(app, ["run", *args, "--only", "T-1", "--run-id", old])

    assert named.exit_code == 1, named.output
    assert _unwrapped(f"run {new} completed T-1 after it") in _unwrapped(named.output), named.output
    assert _unwrapped(f"dop close {old}") in _unwrapped(named.output), named.output
    assert _events_of(tmp_path, old) == before, named.output


def test_a_resume_takes_its_settings_from_no_overtaken_run(tmp_path: Path) -> None:
    base, child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (waiting,) = _run_of(tmp_path, "T-2")
    _edit(base, "rename")
    (tmp_path / "inside").touch()
    _ready(tmp_path)
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    assert ("T-1", "completed") in _statuses(tmp_path)

    found = unfinished_merged_workflow(tmp_path / "runs", child, wave=False)

    assert found is not None
    assert found[0] == waiting


def test_a_damaged_copy_of_the_newest_run_leaves_the_settings_to_an_older_one(tmp_path: Path) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    (newest,) = _run_of(tmp_path, "T-2")
    shutil.rmtree(tmp_path / "runs" / newest / "artifacts")
    base.unlink()  # the file cannot serve instead
    _open(tmp_path)

    result = runner.invoke(app, ["resume", *args])

    assert _statuses(tmp_path) == [("T-1", "completed"), ("T-2", "interrupted")], result.output


def test_the_refusal_of_an_overtaken_run_that_already_ended_asks_for_no_dop_close(tmp_path: Path) -> None:
    _base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1")
    (tmp_path / "inside-fail").touch()
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (old,) = _run_of(tmp_path, "T-1")
    assert EventJournal(tmp_path / "runs" / old).reconstruct().status == "failed"
    (tmp_path / "inside-fail").unlink()
    (tmp_path / "inside").touch()
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _old, new = _run_of(tmp_path, "T-1")

    result = runner.invoke(app, ["run", *args, "--only", "T-1", "--run-id", old])

    assert result.exit_code == 1, result.output
    assert _unwrapped(f"run {new} completed T-1 after it") in _unwrapped(result.output), result.output
    assert _unwrapped("dop close") not in _unwrapped(result.output), result.output


def _resume_detached(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> tuple[Any, list[list[str]]]:
    """`dop resume --detach` with no scheduler behind it: its result and the schedulers it started."""
    real_popen = subprocess.Popen
    started: list[list[str]] = []

    class FakeScheduler:
        pid = 4242

    def fake_popen(argv: list[str], **kw: Any) -> Any:
        if argv[0] == "git":
            return real_popen(argv, **kw)
        started.append(argv)
        return FakeScheduler()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cli, "_await_registration", lambda *a, **kw: None)
    return runner.invoke(app, ["resume", *args, "--detach"]), started


def _asking_doc(tmp_path: Path) -> dict[str, Any]:
    """`_single_doc` ending in a step that cannot run detached."""
    doc = _single_doc(tmp_path)
    doc["modules"]["ask"] = {"type": "exec", "cmd": "true", "interactive": True, "on_detached": "fail"}
    doc["flows"]["build"].append({"use": "ask"})
    return doc


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("on_detached", ["fail", "skip"])
def test_a_detached_resume_checks_the_workflow_of_a_run_that_waits_for_its_wave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_detached: str
) -> None:
    doc = _single_doc(tmp_path)
    doc["modules"]["ask"] = {"type": "exec", "cmd": "true", "interactive": True, "on_detached": on_detached}
    doc["flows"]["build"].append({"use": "ask"})
    _base, args, _single = _single_run_then_pool(tmp_path, single_doc=doc)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    result, started = _resume_detached(monkeypatch, args)

    output = _unwrapped(result.output)
    assert _unwrapped("build/ask") in output, result.output
    assert (result.exit_code, len(started)) == ((1, 0) if on_detached == "fail" else (0, 1)), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_run_names_the_wave_run_that_a_run_it_leaves_waits_for(tmp_path: Path) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")

    result = runner.invoke(app, ["run", *args])

    note = f"unfinished run {single} of this workflow file started with another name or with other pool steps"
    waits = f"dop run leaves it, it waits for wave run {wave}, which has a unit run of T-1"
    assert _unwrapped(f"{note}; {waits}") in _unwrapped(result.output), result.output
    assert _unwrapped("continues it") not in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_run_and_dop_plan_hold_no_run_back_for_a_wave_run(tmp_path: Path) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    _write(base, _single_doc(tmp_path))  # the file has the old name and no pool again
    _ready(tmp_path)
    (tmp_path / "inside").touch()

    assert _planned(tmp_path, Path(args[0])).resume_run_id == single
    result = runner.invoke(app, ["run", *args, "--only", "T-1"])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / single).reconstruct().status == "completed", result.output
    assert ("wave", "interrupted") in _statuses(tmp_path), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize(
    "parked",
    [
        # in start order; a wave then holds T-1
        [("T-2", True), ("T-1", False)],
        [("T-1", True), ("T-2", False)],
        [("T-1", False), ("T-2", True)],
        [("T-2", False), ("T-1", True)],
        # both may be continued now, the older one cannot run detached
        [("T-2", True), ("T-3", False), ("T-1", False)],
    ],
    ids=[
        "older continued",
        "older waiting",
        "newer continued",
        "newer waiting",
        "one of two continued",
    ],
)
def test_a_detached_resume_checks_every_run_it_continues_or_that_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parked: list[tuple[str, bool]]
) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2", "T-3")
    for task, asks in parked:
        _write(base, _asking_doc(tmp_path) if asks else _single_doc(tmp_path))
        runner.invoke(app, ["run", *args, "--only", task])
    pool = _pool_doc(tmp_path)
    pool["modules"]["inside"] = _park_until(tmp_path / "inside2")
    _write(base, pool)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args, "--only", "T-1"])

    result, started = _resume_detached(monkeypatch, args)

    assert (result.exit_code, started) == (1, []), result.output
    assert _unwrapped("on_detached: fail: build/ask") in _unwrapped(result.output), result.output


def test_a_detached_resume_is_not_refused_for_an_overtaken_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    _write(base, _asking_doc(tmp_path))
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _write(base, _single_doc(tmp_path))
    _edit(base, "rename")
    (tmp_path / "inside").touch()
    _ready(tmp_path)
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    assert ("T-1", "completed") in _statuses(tmp_path)

    result, started = _resume_detached(monkeypatch, args)

    assert (result.exit_code, len(started)) == (0, 1), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_detached_resume_of_a_wave_checks_nothing_for_an_overtaken_run_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (old,) = _run_of(tmp_path, "T-1")
    _edit(base, "rename")  # so that dop run starts a new run instead of continuing this one
    (tmp_path / "inside").touch()
    _ready(tmp_path)
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    assert overtaking_run(tmp_path / "runs", EventJournal(tmp_path / "runs" / old)) is not None
    _write(base, _pool_doc(tmp_path))
    _ready(tmp_path)
    runner.invoke(app, ["run", *args])  # parks before its pool
    (wave,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "interrupted"
    base.unlink()  # only the wave run's copy can serve

    result, started = _resume_detached(monkeypatch, args)

    assert (result.exit_code, len(started)) == (0, 1), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_run_waits_for_no_wave_run_of_another_workflow_file(tmp_path: Path) -> None:
    _base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (single,) = _run_of(tmp_path, "T-1")
    _write(tmp_path / "root" / "other.yaml", _pool_doc(tmp_path, "other"))
    other = _write(tmp_path / "repo" / "other.yaml", {"extends": "../root/other.yaml"})
    _ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", str(other), *args[1:]])
    (wave,) = _run_of(tmp_path, "wave")
    assert _unit_runs_of(tmp_path, "T-1", wave)

    assert run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / single), resume=True) is None


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("ended", ["failed", "parked", "closed"])
def test_a_run_waits_for_no_ended_unit_run_of_another_task(tmp_path: Path, ended: str) -> None:
    base, args, single = _single_run_then_pool(tmp_path, after=True)
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    if ended == "failed":
        doc["modules"]["inside"] = {"type": "exec", "cmd": "false"}
    elif ended == "parked":
        park = shlex.quote(json.dumps({"task.park": {"reason": "r", "kind": "question"}}))
        doc["modules"]["inside"] = {"type": "exec", "cmd": f"printf %s {park}", "outputs": ["task.park"]}
    _write(base, doc)
    _write_tasks(tmp_path / "repo" / "tasks.yaml", {"id": "T-1", "status": "blocked"}, {"id": "T-2"})
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _unit_runs_of(tmp_path, "T-2", wave)
    if ended == "closed":
        closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
        assert closed.exit_code == 0, closed.output
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().status == ended
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "interrupted"

    assert run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / single), resume=True) is None


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_run_waits_for_no_kept_lane_that_carries_only_other_tasks(tmp_path: Path) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2", "T-3")
    _write_tasks(
        tmp_path / "repo" / "tasks.yaml",
        {"id": "T-1", "status": "blocked"},
        {"id": "T-2", "parent_id": "P"},
        {"id": "T-3", "parent_id": "P"},
    )
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["modules"]["inside"] = {"type": "exec", "cmd": "test {{task.id}} != T-3"}
    _write(base, doc)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-2 passes, T-3 fails, the unit does not land
    _write_tasks(
        tmp_path / "repo" / "tasks.yaml",
        {"id": "T-1", "status": "blocked"},
        {"id": "T-2", "parent_id": "P", "status": "blocked"},
        {"id": "T-3", "parent_id": "P"},
    )
    doc["modules"]["inside"] = _park_until(tmp_path / "again")
    _write(base, doc)
    runner.invoke(app, ["run", *args])  # parks in T-3
    wave = _run_of(tmp_path, "wave")[-1]
    (unit_run,) = _unit_runs_of(tmp_path, "P", wave)
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().status == "interrupted"
    assert kept_lane_tasks(tmp_path / "runs")["P"] == ["T-2"]

    assert run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / single), resume=True) is None


def test_a_detached_resume_is_not_refused_for_an_older_run_of_a_task_it_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, _child, args = _layout(tmp_path, _asking_doc(tmp_path), "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    doc = _single_doc(tmp_path)
    doc["name"] = "w2"  # another name, so `dop run` starts a second run of the task
    _write(base, doc)
    _ready(tmp_path)
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    assert len(_run_of(tmp_path, "T-1")) == 2

    result, started = _resume_detached(monkeypatch, args)

    assert (result.exit_code, len(started)) == (0, 1), result.output


@pytest.mark.parametrize("parked", [("T-1", "T-2"), ("T-2", "T-1")], ids=["asking older", "asking newer"])
def test_a_detached_resume_is_not_refused_for_a_run_another_process_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parked: tuple[str, str]
) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1", "T-2")
    for task in parked:
        _write(base, _asking_doc(tmp_path) if task == "T-1" else _single_doc(tmp_path))
        runner.invoke(app, ["run", *args, "--only", task])
    (asking,) = _run_of(tmp_path, "T-1")

    with run_lock(tmp_path / "runs", asking):
        result, started = _resume_detached(monkeypatch, args)

    assert (result.exit_code, len(started)) == (0, 1), result.output
    assert _unwrapped("build/ask") not in _unwrapped(result.output), result.output


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_dop_plan_prints_what_dop_resume_prints_for_a_bad_copy_of_the_merged_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    _, child = _resume_layout(tmp_path)
    run_id = _interrupt_after_prep(tmp_path, child)
    (copied,) = (tmp_path / "runs" / run_id / "artifacts").glob("workflow-*.yaml")
    if damage == "missing":
        copied.unlink()
    else:
        copied.write_text("name: other\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(
        app,
        ["plan", str(child), "--runs-dir", str(tmp_path / "runs"), "--repo", str(tmp_path),
         "--tasks", str(_write_tasks(tmp_path / "tasks.yaml")), "--only", "T-1"],
    )

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert f"plan failed: run {run_id}: the merged workflow it started with" in result.stderr
    assert f"is missing or changed; close the run with dop close {run_id}" in result.stderr

# ------------------------------------------------------------------ overtaken by when the task was done


def _hold_of(tmp_path: Path, run_id: str) -> tuple[str, bool] | None:
    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / run_id), resume=True)
    return None if hold is None else (hold.run_id, hold.overtaken)


def _parked_wave_then_parked_run(tmp_path: Path, *, unit: str) -> tuple[list[str], str, str, str]:
    """A wave whose unit run of `T-1` parks (`open`) or completes before the wave parks
    (`completed`), then a run of `T-1` outside a wave that parks until `inside2` exists: the options
    of `dop resume`, and the ids of the wave run, the unit run and the run outside the wave."""
    pool = _pool_doc(tmp_path)
    if unit == "completed":
        pool["modules"]["after"] = _park_until(tmp_path / "after")
        pool["flows"]["build"].append({"use": "after"})
        (tmp_path / "inside").touch()
    base, _child, args = _layout(tmp_path, pool, "T-1")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _run_of(tmp_path, "T-1")
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().status == (
        "interrupted" if unit == "open" else "completed"
    )
    single = _single_doc(tmp_path)
    single["modules"]["inside"] = _park_until(tmp_path / "inside2")
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _unit_run, outside = _run_of(tmp_path, "T-1")
    for flag in ("inside", "inside2", "after"):
        (tmp_path / flag).touch()
    return args, wave, unit_run, outside


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("unit", ["open", "completed"])
def test_a_wave_that_completes_after_a_run_started_overtakes_it_though_its_unit_run_is_older(
    tmp_path: Path, unit: str
) -> None:
    args, wave, unit_run, outside = _parked_wave_then_parked_run(tmp_path, unit=unit)
    journal = EventJournal(tmp_path / "runs" / outside)
    assert overtaking_run(tmp_path / "runs", journal) is None  # the wave has brought nothing yet
    assert _hold_of(tmp_path, outside) == (wave, False)
    before = _events_of(tmp_path, outside)

    first = runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", first.output
    assert overtaking_run(tmp_path / "runs", journal) == unit_run
    second = runner.invoke(app, ["resume", *args])
    for result in (first, second):
        assert result.exit_code == 0, result.output
        assert _unwrapped(f"run {unit_run} completed T-1 after it") in _unwrapped(result.output), result.output
        assert _unwrapped(f"dop close {outside}") in _unwrapped(result.output), result.output
    assert _events_of(tmp_path, outside) == before


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("unit", ["open", "completed"])
def test_a_wave_that_skips_its_land_flow_overtakes_no_run(tmp_path: Path, unit: str) -> None:
    args, wave, _unit_run, outside = _parked_wave_then_parked_run(tmp_path, unit=unit)

    result = runner.invoke(app, ["resume", *args, "--no-land"])

    assert result.exit_code == 0, result.output
    assert "land_skipped" in _events_of(tmp_path, wave), result.output
    assert EventJournal(tmp_path / "runs" / outside).reconstruct().status == "completed", result.output


@pytest.mark.order_free
def test_a_run_outside_a_wave_that_completes_after_another_started_overtakes_it_though_it_is_older(
    tmp_path: Path,
) -> None:
    base, _child, args = _layout(tmp_path, _single_doc(tmp_path), "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (old,) = _run_of(tmp_path, "T-1")
    single = _single_doc(tmp_path)
    single["name"] = "w2"
    single["modules"]["inside"] = _park_until(tmp_path / "inside2")
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _old, new = _run_of(tmp_path, "T-1")
    _write(base, _single_doc(tmp_path))
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    (tmp_path / "inside").touch()
    finished = runner.invoke(app, ["run", *args, "--only", "T-1", "--run-id", old])
    assert EventJournal(tmp_path / "runs" / old).reconstruct().status == "completed", finished.output
    (tmp_path / "inside2").touch()
    before = _events_of(tmp_path, new)

    assert _hold_of(tmp_path, new) == (old, True)
    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, new) == before, result.output
    assert _unwrapped(f"dop close {new}") in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("done_by", ["run", "wave"])
def test_a_run_of_a_reopened_task_is_not_overtaken_by_the_completion_before_it(tmp_path: Path, done_by: str) -> None:
    single = _single_doc(tmp_path)
    single["modules"]["inside"] = _park_until(tmp_path / "inside2")
    base, _child, args = _layout(tmp_path, single if done_by == "run" else _pool_doc(tmp_path), "T-1")
    for flag in ("before", "inside", "inside2"):
        (tmp_path / flag).touch()
    runner.invoke(app, ["run", *args, *(["--only", "T-1"] if done_by == "run" else [])])
    assert set(_runs(tmp_path).values()) == {"completed"}
    (tmp_path / "inside2").unlink()
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")  # a person reopens the task
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    again = _run_of(tmp_path, "T-1")[-1]
    assert EventJournal(tmp_path / "runs" / again).reconstruct().status == "interrupted"
    (tmp_path / "inside2").touch()

    assert _hold_of(tmp_path, again) is None
    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / again).reconstruct().status == "completed", result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("wave_end", ["completed", "unfinished"])
def test_a_task_a_closed_unit_run_landed_from_the_kept_lane_is_not_run_again(tmp_path: Path, wave_end: str) -> None:
    base, args, single = _single_run_then_pool(tmp_path)
    _group_pool(tmp_path, "parent", "T-2")
    _fail_t2_until_t2ok(tmp_path, base)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 passes, T-2 fails: T-1 stays on the kept lane of P
    (first,) = _run_of(tmp_path, "wave")
    _write_tasks(
        tmp_path / "repo" / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "status": "done"},
        {"id": "T-2", "parent_id": "P"},
        {"id": "T-3", "parent_id": "P"},
        {"id": "T-4"},
    )
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    cmd = "test {{task.id}} != T-3 || exit 75"
    doc["modules"]["inside"] = {"type": "exec", "cmd": cmd, "park_on_exit": 75}
    doc["flows"]["build"][1]["land_per"] = "task"
    if wave_end == "unfinished":
        doc["modules"]["after"] = _park_until(tmp_path / "after")
        doc["flows"]["build"].append({"use": "after"})
    _write(base, doc)
    runner.invoke(app, ["run", *args])  # T-2 lands and carries T-1, T-3 parks
    (wave,) = [r for r in _run_of(tmp_path, "wave") if r != first]
    (unit_run,) = _unit_runs_of(tmp_path, "P", wave)
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, single)

    result = runner.invoke(app, ["resume", *args])

    assert _events_of(tmp_path, single) == before, result.output
    status = "completed" if wave_end == "completed" else "interrupted"
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == status, result.output
    assert _hold_of(tmp_path, single) == ((unit_run, True) if wave_end == "completed" else (wave, False))


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_later_wave_that_skips_its_land_flow_overtakes_no_run(tmp_path: Path) -> None:
    _base, args, single = _single_run_then_pool(tmp_path)
    _ready(tmp_path)
    (tmp_path / "before").touch()
    (tmp_path / "inside2").touch()
    result = runner.invoke(app, ["run", *args, "--no-land"])
    (wave,) = _run_of(tmp_path, "wave")
    assert "land_skipped" in _events_of(tmp_path, wave), result.output
    (tmp_path / "inside").touch()

    assert _hold_of(tmp_path, single) is None
    resumed = runner.invoke(app, ["resume", *args])

    assert resumed.exit_code == 0, resumed.output
    assert EventJournal(tmp_path / "runs" / single).reconstruct().status == "completed", resumed.output


def _landing_doc(tmp_path: Path, doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` with a land flow that appends to the file `merged`."""
    doc["scheduler"] = {"land": "land"}
    doc["modules"]["merge"] = {"type": "exec", "access": "base-write", "lock": "base", "cmd": f"echo >> {tmp_path}/merged"}
    doc["flows"]["land"] = [{"use": "merge"}]
    doc["tasks"]["transitions"] = {"success": {"to": "in_review"}, "landed": {"to": "done"}}
    return doc


def _merges(tmp_path: Path) -> int:
    merged = tmp_path / "merged"
    return len(merged.read_text(encoding="utf-8").splitlines()) if merged.exists() else 0


@pytest.mark.order_free
@pytest.mark.parametrize("flags", [["--no-land"], []], ids=["no_land", "land"])
def test_a_run_outside_a_wave_overtakes_only_once_it_landed(tmp_path: Path, flags: list[str]) -> None:
    single = _landing_doc(tmp_path, _single_doc(tmp_path))
    base, _child, args = _layout(tmp_path, single, "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (old,) = _run_of(tmp_path, "T-1")
    renamed = _landing_doc(tmp_path, _single_doc(tmp_path))
    renamed["name"] = "w2"
    renamed["modules"]["inside"] = _park_until(tmp_path / "inside2")
    _write(base, renamed)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _old, new = _run_of(tmp_path, "T-1")
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    (tmp_path / "inside").touch()
    finished = runner.invoke(app, ["run", *args, "--only", "T-1", "--run-id", old, *flags])
    assert EventJournal(tmp_path / "runs" / old).reconstruct().status == "completed", finished.output
    assert ("land_skipped" in _events_of(tmp_path, old)) is bool(flags)
    (tmp_path / "inside2").touch()

    assert _hold_of(tmp_path, new) == (None if flags else (old, True))
    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _merges(tmp_path) == 1, result.output
    status = "completed" if flags else "interrupted"
    assert EventJournal(tmp_path / "runs" / new).reconstruct().status == status, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_wave_lands_a_task_that_a_run_outside_it_completed_without_landing(tmp_path: Path) -> None:
    single = _landing_doc(tmp_path, _single_doc(tmp_path))
    pool = _landing_doc(tmp_path, _pool_doc(tmp_path))
    pool["modules"]["inside"] = _park_until(tmp_path / "inside2")
    base, _child, args = _layout(tmp_path, single, "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (outside,) = _run_of(tmp_path, "T-1")
    _write(base, pool)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # its unit run parks
    (wave,) = _run_of(tmp_path, "wave")
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    (tmp_path / "inside").touch()
    runner.invoke(app, ["run", *args, "--only", "T-1", "--no-land"])  # continues the older run
    assert EventJournal(tmp_path / "runs" / outside).reconstruct().status == "completed"
    assert _merges(tmp_path) == 0
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    (tmp_path / "inside2").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert _merges(tmp_path) == 2, result.output  # the unit run onto the wave lane, the wave onto the base
    assert "land_skipped" not in _events_of(tmp_path, wave), result.output


def _units_done_by_runs_beside(tmp_path: Path, *, first: str) -> tuple[list[str], str]:
    """A wave whose one unit of `T-1` and `T-2` has `T-1` completed by a run outside the wave,
    started before (`run`) or after (`unit`) the unit run, then has its unit run pass `T-1` again
    and park on `T-2`, which another run outside the wave completes: both tasks are done. The
    options of `dop resume`, and the id of the unit run."""
    pool = _pool_doc(tmp_path)
    cmd = f"test -e {tmp_path}/unit-{{{{task.id}}}} || exit 75"
    pool["modules"]["inside"] = {"type": "exec", "cmd": cmd, "park_on_exit": 75}
    pool["tasks"]["transitions"]["success"] = {"to": "done"}
    single = _single_doc(tmp_path)
    for doc in (pool, single):
        doc["intake"] = {"status": ["ready", "in_progress"]}
    base, _child, args = _layout(tmp_path, pool, "T-1", "T-2")
    _group_pool(tmp_path, "parent", "T-2")
    units = yaml.safe_load(base.read_text(encoding="utf-8"))
    (tmp_path / "before").touch()
    if first == "run":
        _write(base, single)
        runner.invoke(app, ["run", *args, "--only", "T-1"])  # parks
        _write(base, units)
    runner.invoke(app, ["run", *args])  # its unit run parks on T-1
    (wave,) = _run_of(tmp_path, "wave")
    (unit_run,) = _unit_runs_of(tmp_path, "P", wave)
    (tmp_path / "inside").touch()
    _write(base, single)
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (tmp_path / "unit-T-1").touch()
    _write(base, units)
    runner.invoke(app, ["resume", *args])  # passes T-1 again, parks on T-2
    _write(base, single)
    runner.invoke(app, ["run", *args, "--only", "T-2"])
    _write(base, units)
    assert _task_statuses(tmp_path) == {"T-1": "done", "T-2": "done"}
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().passed_tasks == ["T-1"]
    return args, unit_run


def _task_statuses(tmp_path: Path) -> dict[str, str]:
    rows = yaml.safe_load((tmp_path / "repo" / "tasks.yaml").read_text(encoding="utf-8"))["tasks"]
    return {row["id"]: row["status"] for row in rows}


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("first", ["unit", "run"])
def test_a_pass_a_closed_unit_run_never_landed_does_not_fail_a_done_task(tmp_path: Path, first: str) -> None:
    args, unit_run = _units_done_by_runs_beside(tmp_path, first=first)
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _task_statuses(tmp_path) == {"T-1": "done", "T-2": "done"}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_an_interrupted_unit_run_lands_a_task_it_passed_again(tmp_path: Path) -> None:
    args, unit_run = _units_done_by_runs_beside(tmp_path, first="unit")
    (tmp_path / "unit-T-2").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    state = EventJournal(tmp_path / "runs" / unit_run).reconstruct()
    assert state.status == "completed" and "T-1" in state.landed_tasks, result.output


def _post_landing_doc(tmp_path: Path, doc: dict[str, Any], steps: list[Any], *, git: bool = False) -> dict[str, Any]:
    """`_landing_doc` with the land flow `steps` of `merge`, which appends to `merged`, or in a git
    repo fast-forwards the base; `post`, which parks until `post` exists; `check`, `post` as a
    `base-write` node; and `prepare`, a `base-write` node that leaves the base as it is."""
    doc = _landing_doc(tmp_path, doc)
    if git:
        cmd = f"git -C {{{{base.dir}}}} merge -q --ff-only {{{{lane.branch}}}} && echo >> {tmp_path}/merged"
        doc["modules"]["merge"]["cmd"] = cmd
        doc["modules"]["change"] = {"type": "exec", "cmd": "git commit -q --allow-empty -m change"}
        doc["flows"]["build"].append({"use": "change"})
    doc["modules"]["post"] = _park_until(tmp_path / "post")
    doc["modules"]["check"] = {**_park_until(tmp_path / "post"), "access": "base-write"}
    doc["modules"]["prepare"] = {"type": "exec", "access": "base-write", "cmd": "true"}
    doc["flows"]["land"] = [{"use": step} if isinstance(step, str) else step for step in steps]
    return doc


def _finished_with_no_land(
    tmp_path: Path,
    steps: list[Any],
    *,
    git: bool = False,
    merge_parks: bool = False,
    flows: dict[str, Any] | None = None,
    modules: dict[str, Any] | None = None,
    edit: Callable[[dict[str, Any]], None] | None = None,
    extends: bool = True,
) -> tuple[list[str], str, str]:
    """A parked run `old` of `T-1`, then a run `new` that stops in its land flow `steps` and is
    finished with `--no-land`: the options of `dop resume`, and the ids of `old` and `new`."""
    single = _post_landing_doc(tmp_path, _single_doc(tmp_path), steps, git=git)
    single["modules"]["pick"] = {
        "type": "exec",
        "cmd": """echo '{"pick.way": "merge"}'""",
        "outputs": [{"name": "pick.way", "enum": ["merge", "other"]}],
    }
    single["flows"].update(flows or {})
    single["modules"].update(modules or {})
    base, _child, args = _layout(tmp_path, single, "T-1")
    if not extends:
        args[0] = str(base)  # a resume of a file without `extends` reads it as it is now
    if git:
        _git_repo(tmp_path / "repo")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (old,) = _run_of(tmp_path, "T-1")
    single["name"] = "w2"
    single["modules"]["inside"] = _park_until(tmp_path / "inside2")
    if merge_parks:
        cmd = f"test -e {tmp_path}/merge-ok || exit 75; {single['modules']['merge']['cmd']}"
        single["modules"]["merge"].update(cmd=cmd, park_on_exit=75)
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    (tmp_path / "inside2").touch()
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    _old, new = _run_of(tmp_path, "T-1")
    assert EventJournal(tmp_path / "runs" / new).reconstruct().status == "interrupted"
    if edit is not None:
        edit(single)
        _write(base, single)
        _write_tasks(tmp_path / "repo" / "tasks.yaml")
    finished = runner.invoke(app, ["run", *args, "--only", "T-1", "--run-id", new, "--no-land"])
    assert EventJournal(tmp_path / "runs" / new).reconstruct().status == "completed", finished.output
    (tmp_path / "merge-ok").touch()
    (tmp_path / "post").touch()
    (tmp_path / "inside").touch()
    return args, old, new


def _git_repo(repo: Path) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    for command in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@example.com"]):
        subprocess.run(["git", "-C", str(repo), *command], check=True)
    (repo / ".gitignore").write_text(".dopflow/\ntasks.yaml\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), *identity, "commit", "-q", "-m", "init"], check=True)


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("steps", "git"),
    [(["merge", "post"], False), (["prepare", "merge", "post"], False), (["merge", "check"], True)],
    ids=["a later step parks", "with a base-write step before", "a later base-write step parks"],
)
def test_a_run_finished_with_no_land_after_its_merge_still_overtakes(
    tmp_path: Path, steps: list[str], git: bool
) -> None:
    args, old, new = _finished_with_no_land(tmp_path, steps, git=git)
    assert "land_skipped" not in _events_of(tmp_path, new)
    before = _events_of(tmp_path, old)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _merges(tmp_path) == 1, result.output
    assert _events_of(tmp_path, old) == before, result.output
    assert _unwrapped(f"dop close {old}") in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("steps", "git"),
    [(["merge"], False), (["prepare", "merge"], False), (["prepare", "post", "merge"], False), (["merge"], True)],
    ids=["the merge parks", "after a base-write step", "before the merge starts", "the merge parks in a repo"],
)
def test_a_run_finished_with_no_land_that_never_merged_overtakes_nothing(
    tmp_path: Path, steps: list[str], git: bool
) -> None:
    merge_parks = "post" not in steps
    args, old, new = _finished_with_no_land(tmp_path, steps, git=git, merge_parks=merge_parks)
    assert "land_skipped" in _events_of(tmp_path, new)
    assert _merges(tmp_path) == 0

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / old).reconstruct().status == "completed", result.output


_WHEN_MERGE = {"use": "merge", "when": "run.id != ''"}
_SWITCH = {"id": "route", "type": "switch", "by": "pick.way", "cases": {"merge": "merging", "other": "idle"}}
_MERGING = {"merging": [{"use": "merge"}], "idle": [{"use": "inside"}]}


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("steps", "flows"),
    [
        (["prepare", "post", _WHEN_MERGE], None),
        (["prepare", "post", {"type": "subflow", "run": "merging", "when": "run.id != ''"}], _MERGING),
        (["pick", "prepare", "post", _SWITCH], _MERGING),
        (["prepare", "post", {"type": "subflow", "run": "merging"}], {"merging": [_WHEN_MERGE]}),
    ],
    ids=["when", "subflow with when", "switch", "when in a subflow"],
)
def test_a_run_finished_with_no_land_before_a_conditional_merge_overtakes_nothing(
    tmp_path: Path, steps: list[Any], flows: dict[str, Any] | None
) -> None:
    args, old, new = _finished_with_no_land(tmp_path, steps, git=True, flows=flows)
    assert "land_skipped" in _events_of(tmp_path, new)
    assert _merges(tmp_path) == 0

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / old).reconstruct().status == "completed", result.output


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("steps", "flows"),
    [
        (["prepare", _WHEN_MERGE, "post"], None),
        (["prepare", {"use": "merge", "when": "run.id == ''"}, "post"], None),
        (["pick", _SWITCH, "post"], _MERGING),
        (["pick", {**_SWITCH, "cases": {"merge": "idle", "other": "merging"}}, "prepare", "post"],
         {"merging": [{"use": "merge"}], "idle": [{"use": "prepare"}]}),
    ],
    ids=["behind when", "when decided false", "in a switch case", "switch case not chosen"],
)
def test_a_run_finished_with_no_land_past_its_conditional_steps_still_overtakes(
    tmp_path: Path, steps: list[Any], flows: dict[str, Any] | None
) -> None:
    args, old, new = _finished_with_no_land(tmp_path, steps, flows=flows)
    assert "land_skipped" not in _events_of(tmp_path, new)
    before = _events_of(tmp_path, old)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, old) == before, result.output


@pytest.mark.order_free
@pytest.mark.parametrize(
    ("edge", "after"),
    [
        ({"goto": "gate"}, []),
        ({"call": "fix", "then": "gate"}, []),
        ({"goto": "after", "then": "gate"}, [{"id": "after", "use": "fix"}]),
    ],
    ids=["goto", "call then", "goto a later step then"],
)
def test_an_edge_back_takes_back_the_skip_of_a_conditional_merge(
    tmp_path: Path, edge: dict[str, str], after: list[dict[str, str]]
) -> None:
    looped = tmp_path / "looped"
    flaky = {"use": "flaky", "on_fail": {**edge, "max": 1}}
    steps: list[Any] = ["prepare", {"use": "gate"}, {"use": "merge", "when": "run.id == ''"}, flaky, *after]
    modules = {
        "gate": {"type": "exec", "cmd": f"test ! -e {looped} || exit 75", "park_on_exit": 75},
        "flaky": {"type": "exec", "cmd": f"touch {looped}; false"},
        "fix": {"type": "exec", "cmd": "true"},
    }

    _args, _old, new = _finished_with_no_land(tmp_path, steps, modules=modules)

    assert "land_skipped" in _events_of(tmp_path, new)


@pytest.mark.order_free
def test_a_no_land_finish_ends_after_the_chosen_case_flow_is_renamed(tmp_path: Path) -> None:
    flows = {"merging": [{"use": "post"}, {"use": "merge"}], "idle": [{"use": "inside"}]}

    def rename(doc: dict[str, Any]) -> None:
        doc["flows"]["merging2"] = doc["flows"].pop("merging")
        doc["flows"]["land"][-1]["cases"] = {"merge": "merging2", "other": "idle"}

    _args, _old, new = _finished_with_no_land(
        tmp_path, ["pick", "prepare", _SWITCH], flows=flows, edit=rename, extends=False
    )

    assert "land_skipped" in _events_of(tmp_path, new)


@pytest.mark.order_free
def test_a_no_land_finish_ends_on_land_subflows_that_form_a_cycle(tmp_path: Path) -> None:
    steps: list[Any] = ["prepare", "post", {"type": "subflow", "run": "again"}]
    flows = {"again": [{"type": "subflow", "run": "land"}]}

    _args, _old, new = _finished_with_no_land(tmp_path, steps, flows=flows)

    assert "land_skipped" not in _events_of(tmp_path, new)


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_wave_finished_with_no_land_before_a_conditional_merge_overtakes_nothing(tmp_path: Path) -> None:
    single = _post_landing_doc(tmp_path, _single_doc(tmp_path), ["merge"])
    steps: list[Any] = ["prepare", "post", {"use": "merge", "when": "run.id == wave.id"}]
    pool = _post_landing_doc(tmp_path, _pool_doc(tmp_path), steps)
    pool["modules"]["post"]["cmd"] = f"test {{{{run.id}}}} != {{{{wave.id}}}} || test -e {tmp_path}/post || exit 75"
    base, _child, args = _layout(tmp_path, single, "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (outside,) = _run_of(tmp_path, "T-1")
    _write(base, pool)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    _open(tmp_path)
    runner.invoke(app, ["run", *args])  # the wave prepares and parks in `post`
    (wave,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "interrupted"

    result = runner.invoke(app, ["run", *args, "--no-land"])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert "land_skipped" in _events_of(tmp_path, wave), result.output
    assert _merges(tmp_path) == 0
    assert _hold_of(tmp_path, outside) is None, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_wave_finished_with_no_land_after_its_merge_still_overtakes(tmp_path: Path) -> None:
    single = _post_landing_doc(tmp_path, _single_doc(tmp_path), ["merge"])
    pool = _post_landing_doc(tmp_path, _pool_doc(tmp_path), ["merge", "post"])
    pool["modules"]["post"]["cmd"] = f"test {{{{run.id}}}} != {{{{wave.id}}}} || test -e {tmp_path}/post || exit 75"
    base, _child, args = _layout(tmp_path, single, "T-1")
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (outside,) = _run_of(tmp_path, "T-1")
    _write(base, pool)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    _open(tmp_path)
    runner.invoke(app, ["run", *args])  # the wave merges and parks in `post`
    (wave,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "interrupted"

    result = runner.invoke(app, ["run", *args, "--no-land"])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert "land_skipped" not in _events_of(tmp_path, wave), result.output
    hold = _hold_of(tmp_path, outside)
    assert hold is not None and hold[1], result.output


@pytest.mark.usefixtures("pool_order")
def test_a_continued_wave_of_an_edited_base_keeps_the_intake_filters_it_started_with(tmp_path: Path) -> None:
    doc = wave_tests._data()
    doc["flows"]["build"][1]["intake"] = "live"
    base = _write(tmp_path / "root" / "base.yaml", doc)
    child = _write(tmp_path / "repo" / "dopflow.yaml", {"extends": "../root/base.yaml"})
    tasks = wave_tests._tasks(
        tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "labels": ["later"]}
    )

    def engine_of(harness: Any, execs: Any) -> StepEngine:
        engine = wave_tests._engine(load_workflow(child), tmp_path, tasks, harness, execs)
        engine.workflow_path = child
        return engine

    class Hanging(wave_tests.FakeHarness):
        async def _run_session(self, req: Any, on_event: Any) -> Any:
            if req.env["DOP_TASK_ID"] == "T-2":
                if on_event is not None:
                    on_event({"type": "session", "session_id": "s-T-2"})
                await asyncio.sleep(3600)
            return await super()._run_session(req, on_event)

    first = engine_of(Hanging(), wave_tests.Execs())._with_intake(parse_intake_filters(["label!=later"]))
    run_id = _interrupt(first, hung="T-2", ended=("T-1",))
    doc["intake"] = {"exclude_labels": ["unused"]}  # the files now merge differently
    _write(base, doc)

    execs = wave_tests.Execs()
    outcome = asyncio.run(engine_of(wave_tests.FakeHarness(), execs).run_wave())

    assert outcome.run_id == run_id and outcome.ok, outcome.error
    assert any(c.startswith("commit T-2") for c in execs.cmds())
    assert not [c for c in execs.cmds() if "T-3" in c]


@pytest.mark.order_free
def test_a_second_pass_with_no_land_skips_the_land_flow_and_overtakes_nothing(tmp_path: Path) -> None:
    single = _post_landing_doc(tmp_path, _single_doc(tmp_path), ["merge"], git=True)
    base, _child, args = _layout(tmp_path, single, "T-1")
    _git_repo(tmp_path / "repo")
    (tmp_path / "inside").touch()
    runner.invoke(app, ["run", *args, "--only", "T-1"])  # lands
    (first,) = _run_of(tmp_path, "T-1")
    assert _merges(tmp_path) == 1
    single["name"] = "w2"
    single["modules"]["inside"] = _park_until(tmp_path / "inside2")
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    runner.invoke(app, ["run", *args, "--only", "T-1"])  # the reopened task parks
    _first, reopened = _run_of(tmp_path, "T-1")
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    (tmp_path / "inside2").touch()

    again = runner.invoke(app, ["run", *args, "--only", "T-1", "--run-id", first, "--no-land"])

    assert again.exit_code == 0, again.output
    assert "land_skipped" in _events_of(tmp_path, first), again.output
    assert _merges(tmp_path) == 1
    result = runner.invoke(app, ["resume", *args])
    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / reopened).reconstruct().status == "completed", result.output
    assert _merges(tmp_path) == 2, result.output


@pytest.mark.order_free
def test_a_second_pass_finished_with_no_land_after_its_merge_skips_nothing(tmp_path: Path) -> None:
    single = _post_landing_doc(tmp_path, _single_doc(tmp_path), ["merge", "post"])
    _base, _child, args = _layout(tmp_path, single, "T-1")
    (tmp_path / "inside").touch()
    (tmp_path / "post").touch()
    runner.invoke(app, ["run", *args, "--only", "T-1"])  # lands
    (run_id,) = _run_of(tmp_path, "T-1")
    (tmp_path / "post").unlink()
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    again = ["run", *args, "--only", "T-1", "--run-id", run_id]
    runner.invoke(app, again)  # the second pass merges and parks in `post`
    assert EventJournal(tmp_path / "runs" / run_id).reconstruct().status == "interrupted"
    assert _merges(tmp_path) == 2
    (tmp_path / "post").touch()

    result = runner.invoke(app, [*again, "--no-land"])

    assert EventJournal(tmp_path / "runs" / run_id).reconstruct().status == "completed", result.output
    assert "land_skipped" not in _events_of(tmp_path, run_id), result.output


@pytest.mark.order_free
def test_passes_of_a_completed_run_overtake_one_by_one(tmp_path: Path) -> None:
    single = _post_landing_doc(tmp_path, _single_doc(tmp_path), ["merge", "post"], git=True)
    single["modules"]["inside"] = _park_until(tmp_path / "inside_b")
    base, _child, args = _layout(tmp_path, single, "T-1")
    _git_repo(tmp_path / "repo")
    (tmp_path / "post").touch()

    def define(name: str, inside: dict[str, Any]) -> None:
        single["name"] = name
        single["modules"]["inside"] = inside
        _write(base, single)
        _write_tasks(tmp_path / "repo" / "tasks.yaml")

    def overtaking(run_id: str) -> str | None:
        return overtaking_run(tmp_path / "runs", EventJournal(tmp_path / "runs" / run_id))

    passing = {"type": "exec", "cmd": "true"}
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    (before_first,) = _run_of(tmp_path, "T-1")
    define("w2", passing)
    runner.invoke(app, ["run", *args, "--only", "T-1"])  # lands
    _before, landed = _run_of(tmp_path, "T-1")
    again = ["run", *args, "--only", "T-1", "--run-id", landed]
    assert overtaking(before_first) == landed

    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    runner.invoke(app, [*again, "--no-land"])  # a pass that lands nothing keeps the landed one
    assert "land_skipped" in _events_of(tmp_path, landed)
    assert overtaking(before_first) == landed

    define("w3", _park_until(tmp_path / "inside_c"))
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    before_third = _run_of(tmp_path, "T-1")[-1]
    define("w3", passing)
    (tmp_path / "post").unlink()
    runner.invoke(app, again)  # merges, parks in `post`
    runner.invoke(app, [*again, "--no-land"])

    assert overtaking(before_third) == landed


@pytest.mark.order_free
def test_a_resume_of_a_second_pass_runs_the_workflow_that_pass_started_with(tmp_path: Path) -> None:
    single = _post_landing_doc(tmp_path, _single_doc(tmp_path), ["merge"], git=True)
    base, _child, args = _layout(tmp_path, single, "T-1")
    _git_repo(tmp_path / "repo")
    (tmp_path / "inside").touch()
    runner.invoke(app, ["run", *args, "--only", "T-1"])  # lands through `land`
    (run_id,) = _run_of(tmp_path, "T-1")
    single["scheduler"] = {"land": "land2"}
    single["flows"]["land2"] = [{"use": "merge"}, {"use": "post"}]
    single["resume"] = {"on_change": "stop"}
    _write(base, single)
    _write_tasks(tmp_path / "repo" / "tasks.yaml")
    again = ["run", *args, "--only", "T-1", "--run-id", run_id]
    runner.invoke(app, again)  # the second pass merges and parks in `land2/post`
    assert _merges(tmp_path) == 2

    result = runner.invoke(app, again)  # its resume runs `land2/post` again, which parks

    assert EventJournal(tmp_path / "runs" / run_id).reconstruct().status == "interrupted", result.output

    result = runner.invoke(app, [*again, "--no-land"])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / run_id).reconstruct().status == "completed", result.output
    assert "land_skipped" not in _events_of(tmp_path, run_id), result.output
