"""A workflow file that `extends` another: the merge, variable expansion, the lookup of prompt and
board paths, the files its errors name, and resuming on the merged workflow the run started with."""

import asyncio
import hashlib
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

from dopflow.cli import _wave_workflow, app
from dopflow.engine import ExecResult, StepEngine, WaveRefused, build_plan
from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent, WorkflowChangedEvent
from dopflow.json_schema import json_schema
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
    assert schema["else"] == {"required": ["name", "modules", "flows"]}
    assert "required" not in schema
