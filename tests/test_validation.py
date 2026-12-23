"""`dop validate` checks that read prompt files: findings loops reach their prompt, declared outputs have a reader."""

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.schema import PathsSpec, load_workflow
from dopflow.validation import validate_workflow

REPO = Path(__file__).resolve().parents[1]
ENV = {"COLUMNS": "300"}


def _write(tmp_path: Path, prompts: dict[str, str], data: dict[str, Any]) -> Path:
    (tmp_path / "wf").mkdir()
    for name, text in prompts.items():
        path = tmp_path / "wf" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    wf = tmp_path / "wf" / "workflow.yaml"
    wf.write_text(yaml.safe_dump({"name": "t", **data}), encoding="utf-8")
    return wf


def _loop_workflow(review_outputs: list[str] | None = None) -> dict[str, Any]:
    return {
        "modules": {
            "impl": {"type": "agent", "prompt": "prompts/impl.md"},
            "fix": {"type": "agent", "prompt": "prompts/fix.md"},
            "gate": {"type": "exec", "cmd": "true"},
            "rev": {"type": "agent", "prompt": "prompts/rev.md", "outputs": review_outputs or ["rev.findings"]},
        },
        "flows": {
            "build": [
                {"use": "impl"},
                {"use": "gate"},
                {"use": "rev", "on_findings": {"goto": "impl", "max": 2}},
                {"id": "more", "type": "subflow", "run": "resolve"},
            ],
            "resolve": [
                {"use": "fix"},
                {"id": "check", "use": "rev", "on_findings": {"goto": "fix", "max": 2}},
            ],
        },
    }


def _validate(wf: Path) -> Any:
    return CliRunner().invoke(app, ["validate", str(wf)], env=ENV)


# ------------------------------------------------------------------ findings loops (AC #1)


def test_validate_fails_when_a_findings_loop_does_not_reach_the_prompt(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "do {{task.title}}", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "review"},
        _loop_workflow(),
    )
    res = _validate(wf)
    assert res.exit_code == 1, res.output
    assert "flow 'build' step 'rev'" in res.output
    assert "module 'impl'" in res.output
    assert "'rev.findings'" in res.output
    assert "flow 'resolve'" not in res.output


def test_findings_loop_in_a_non_entry_flow_is_checked(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{history.rev.findings}}", "prompts/fix.md": "fix", "prompts/rev.md": "review"},
        _loop_workflow(),
    )
    res = _validate(wf)
    assert res.exit_code == 1
    assert "flow 'resolve' step 'check'" in res.output
    assert "module 'fix'" in res.output


def test_findings_loop_passes_with_direct_or_history_reference(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        {
            "prompts/impl.md": "{{ history.rev.findings }}",
            "prompts/fix.md": "{{history.rev.findings.0}}",
            "prompts/rev.md": "review",
        },
        _loop_workflow(),
    )
    res = _validate(wf)
    assert res.exit_code == 0, res.output
    assert "warning" not in res.output


def test_prompt_paths_resolve_relative_to_the_workflow_file(tmp_path: Path, monkeypatch: Any) -> None:
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{history.rev.findings}}", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"},
        _loop_workflow(),
    )
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "impl.md").write_text("nothing", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert validate_workflow(load_workflow(wf), wf.parent).errors == []
    assert validate_workflow(load_workflow(wf), tmp_path).errors != []


def test_a_direct_reference_counts_for_every_declared_output(tmp_path: Path) -> None:
    data = _loop_workflow(["sec.findings"])
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{sec.findings}}", "prompts/fix.md": "{{history.sec.findings}}", "prompts/rev.md": "r"},
        data,
    )
    assert validate_workflow(load_workflow(wf), wf.parent).errors == []
    (wf.parent / "prompts" / "impl.md").write_text("nothing", encoding="utf-8")
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert len(report.errors) == 1
    assert "flow 'build' step 'rev'" in report.errors[0] and "'sec.findings'" in report.errors[0]
    assert "(add {{sec.findings}} or {{history.sec.findings}})" in report.errors[0]


def test_review_findings_reaches_a_prompt_directly(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{review.findings}}", "prompts/fix.md": "{{review.findings}}", "prompts/rev.md": "r"},
        _loop_workflow(["review.findings"]),
    )
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []


def test_a_pool_items_expression_reads_an_output(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.leaves"])
    data["flows"]["build"].append({"id": "leaves", "type": "pool", "items": "rev.leaves", "run": "resolve"})
    data["scheduler"] = {"land": "land"}
    data["flows"]["land"] = [{"use": "gate"}]
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{history.rev.findings}}", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"},
        data,
    )
    assert validate_workflow(load_workflow(wf), wf.parent).warnings == []


def test_loop_to_a_non_agent_step_is_not_checked(tmp_path: Path) -> None:
    data = _loop_workflow()
    data["flows"]["build"][2]["on_findings"]["goto"] = "gate"
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "x", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"},
        data,
    )
    assert validate_workflow(load_workflow(wf), wf.parent).errors == []


# ------------------------------------------------------------------ unread outputs (AC #2)


def test_validate_warns_on_an_output_nothing_reads(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{history.rev.findings}}", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"},
        _loop_workflow(["rev.findings", "rev.summary", "review.criteria"]),
    )
    res = _validate(wf)
    assert res.exit_code == 0, res.output
    assert "warning" in res.output
    assert "module 'rev' declares output 'rev.summary'" in res.output
    # the engine reads review.criteria
    assert "'review.criteria'" not in res.output
    assert "'rev.findings'" not in res.output


def test_validate_does_not_warn_on_an_unread_optional_output(tmp_path: Path) -> None:
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{history.rev.findings}}", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"},
        _loop_workflow(["rev.findings", {"name": "rev.summary", "optional": True}, "review.criteria"]),
    )
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []


def test_outputs_read_by_cmd_when_or_edge_condition_do_not_warn(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.a", "rev.b", "rev.c", "rev.d"])
    data["modules"]["gate"]["cmd"] = "echo {{history.rev.a}}"
    data["flows"]["build"][1]["when"] = "history.rev.b == 'x'"
    data["flows"]["build"][2]["on_findings"]["when"] = "not history.rev.c"
    data["modules"]["impl"]["prompt"] = "prompts/impl.md"
    wf = _write(
        tmp_path,
        {
            "prompts/impl.md": "{{history.rev.findings}} {{history.rev.d}}",
            "prompts/fix.md": "{{history.rev.findings}}",
            "prompts/rev.md": "r",
        },
        data,
    )
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []


def test_a_quoted_literal_in_a_condition_is_no_reader(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.a"])
    data["flows"]["build"][1]["when"] = "'rev.a' in task.labels"
    wf = _write(
        tmp_path,
        {"prompts/impl.md": "{{history.rev.findings}}", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"},
        data,
    )
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.warnings and "'rev.a'" in report.warnings[0]


# ------------------------------------------------------------------ dopflow.yaml (AC #3)


def test_dopflow_yaml_validates_without_errors_or_warnings() -> None:
    wf = REPO / "dopflow.yaml"
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []
    res = _validate(wf)
    assert res.exit_code == 0, res.output
    assert "warning" not in res.output


def test_a_missing_prompt_file_is_named(tmp_path: Path) -> None:
    wf = _write(tmp_path, {"prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"}, _loop_workflow())
    errors = validate_workflow(load_workflow(wf), wf.parent).errors
    assert len(errors) == 1
    assert "prompt file 'prompts/impl.md' does not exist" in errors[0]


# ------------------------------------------------------------------ unknown names and output order


_PROMPTS = {"prompts/impl.md": "{{history.rev.findings}}", "prompts/fix.md": "{{history.rev.findings}}", "prompts/rev.md": "r"}


def test_validate_fails_on_an_unknown_name_in_when(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.ok"])
    data["flows"]["resolve"][1]["when"] = "revv.ok and task.id != 'x'"
    wf = _write(tmp_path, _PROMPTS, data)
    res = _validate(wf)
    assert res.exit_code == 1, res.output
    assert "flow 'resolve' step 'check'" in res.output
    assert "'revv.ok'" in res.output
    assert "'task.id'" not in res.output


def test_validate_fails_on_an_unknown_name_in_an_edge_condition(tmp_path: Path) -> None:
    data = _loop_workflow()
    data["flows"]["build"][1]["on_fail"] = {"goto": "impl", "when": "not faillure.node", "max": 1}
    wf = _write(tmp_path, _PROMPTS, data)
    errors = validate_workflow(load_workflow(wf), wf.parent).errors
    assert len(errors) == 1
    assert "flow 'build' step 'gate'" in errors[0] and "on_fail.when" in errors[0] and "'faillure.node'" in errors[0]


def test_an_unknown_history_key_in_when_fails(tmp_path: Path) -> None:
    data = _loop_workflow()
    data["flows"]["build"][1]["when"] = "history.rev.finding"
    wf = _write(tmp_path, _PROMPTS, data)
    errors = validate_workflow(load_workflow(wf), wf.parent).errors
    assert len(errors) == 1 and "'history.rev.finding'" in errors[0]


def test_built_in_names_keywords_and_literals_in_when_pass(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.verdict"])
    data["flows"]["build"][1]["when"] = (
        "run.fresh and not diff.touches_tests or 'x' in task.labels and attempt.number != 2 "
        "or unit.id == None or base.ref == lane.branch or failure.error == False or milestone == True"
    )
    data["flows"]["build"][2]["on_findings"]["when"] = "rev.verdict == 'fix' or history.rev.findings"
    wf = _write(tmp_path, _PROMPTS, data)
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []


def test_pool_items_are_not_checked_for_unknown_names(tmp_path: Path) -> None:
    data = _loop_workflow()
    data["flows"]["build"].append({"id": "units", "type": "pool", "items": "wave.units", "run": "resolve"})
    data["flows"]["land"] = [{"use": "gate"}]
    data["scheduler"] = {"land": "land"}
    wf = _write(tmp_path, _PROMPTS, data)
    assert validate_workflow(load_workflow(wf), wf.parent).errors == []


def test_wave_names_and_pool_outputs_in_conditions_are_known(tmp_path: Path) -> None:
    data = _loop_workflow()
    data["flows"]["build"].append({"id": "units", "type": "pool", "items": "wave.units", "run": "resolve"})
    data["flows"]["build"].append({"id": "after", "use": "gate", "when": "units.not_landed or wave.id == 'x'"})
    data["flows"]["land"] = [{"use": "gate", "when": "units.landed"}]
    data["scheduler"] = {"land": "land"}
    wf = _write(tmp_path, _PROMPTS, data)
    assert validate_workflow(load_workflow(wf), wf.parent).errors == []


def test_example_build_workflow_validates_without_errors() -> None:
    wf = REPO / "examples" / "build.yaml"
    assert validate_workflow(load_workflow(wf), wf.parent).errors == []


def test_validate_warns_on_unknown_placeholders(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.summary"])
    data["modules"]["gate"]["cmd"] = "echo {{task.id}} {{securty.findings}}"
    data["tasks"] = {
        "comments": [{"node": "rev", "template": "{{output.rev.summary}} {{output}} {{attempt.ref}} {{outptu.x}} {{output.rev.sumary}}"}],
        "transitions": {"failure": {"to": "blocked", "comment": "{{transition.reason}} {{transitoin.reason}}"}},
    }
    prompts = {**_PROMPTS, "prompts/rev.md": "{{task.title}} {{rev.summary}} {{base.dir}} {{tsk.title}}"}
    wf = _write(tmp_path, prompts, data)
    res = _validate(wf)
    assert res.exit_code == 0, res.output
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == []
    text = "\n".join(report.warnings)
    assert len(report.warnings) == 5, text
    assert "module 'gate'" in text and "'{{securty.findings}}'" in text
    assert "module 'rev'" in text and "'{{tsk.title}}'" in text
    assert "tasks.comments" in text and "'{{outptu.x}}'" in text and "'{{output.rev.sumary}}'" in text
    assert "'{{output.rev.summary}}'" not in text and "'{{output}}'" not in text
    assert "tasks.transitions.failure" in text and "'{{transitoin.reason}}'" in text


def test_output_and_transition_placeholders_are_known_only_where_the_engine_sets_them(tmp_path: Path) -> None:
    data = _loop_workflow()
    data["modules"]["gate"]["cmd"] = "echo {{transition.reason}} {{output.rev.findings}}"
    wf = _write(tmp_path, _PROMPTS, data)
    warnings = validate_workflow(load_workflow(wf), wf.parent).warnings
    assert len(warnings) == 2


def test_comments_and_transitions_count_as_output_readers(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.summary", "rev.note"])
    data["tasks"] = {
        "comments": [{"node": "rev", "template": "{{output.rev.summary}}"}],
        "transitions": {"success": {"to": "in_review", "comment": "{{rev.note}}"}},
    }
    wf = _write(tmp_path, _PROMPTS, data)
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []


def test_validate_warns_when_a_condition_reads_an_output_only_a_later_step_produces(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.ok"])
    data["flows"]["build"][1]["when"] = "rev.ok"
    del data["flows"]["build"][2]["on_findings"]  # without the loop, no `rev` runs before `gate`
    wf = _write(tmp_path, _PROMPTS, data)
    res = _validate(wf)
    assert res.exit_code == 0, res.output
    warnings = validate_workflow(load_workflow(wf), wf.parent).warnings
    assert len(warnings) == 1
    assert "flow 'build' step 'gate'" in warnings[0] and "'rev.ok'" in warnings[0]


def test_an_earlier_step_or_a_looping_edge_produces_the_output(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.ok"])
    # the step's own edge condition runs after the step
    data["flows"]["build"][2]["on_findings"]["when"] = "rev.ok"
    # resolve: `fix` loops back from `check`, which produces rev.ok
    data["flows"]["resolve"][0]["when"] = "rev.ok"
    wf = _write(tmp_path, _PROMPTS, data)
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []


def test_a_subflow_sees_the_outputs_of_the_steps_before_its_call(tmp_path: Path) -> None:
    data = _loop_workflow(["rev.findings", "rev.ok"])
    data["flows"]["resolve"] = [{"use": "fix", "when": "rev.ok"}]
    data["flows"]["build"].pop()  # the call under test is the only one
    data["flows"]["build"].append({"type": "subflow", "run": "resolve"})
    wf = _write(tmp_path, _PROMPTS, data)
    report = validate_workflow(load_workflow(wf), wf.parent)
    assert report.errors == [] and report.warnings == []
    data["flows"]["build"].insert(0, {"type": "subflow", "run": "resolve"})
    data["flows"]["build"].pop()
    (tmp_path / "before").mkdir()
    wf2 = _write(tmp_path / "before", _PROMPTS, data)
    warnings = validate_workflow(load_workflow(wf2), wf2.parent).warnings
    assert len(warnings) == 1 and "flow 'resolve' step 'fix'" in warnings[0]


# ------------------------------------------------------------------ exec cmds that leave the worktree


def _exec_report(tmp_path: Path, cmd: str, access: str | None) -> Any:
    module: dict[str, Any] = {"type": "exec", "cmd": cmd}
    if access:
        module["access"] = access
    wf = _write(tmp_path, {}, {"modules": {"run": module}, "flows": {"build": [{"use": "run"}]}})
    return validate_workflow(load_workflow(wf), wf.parent)


@pytest.mark.parametrize("access", [None, "read-only", "worktree-write"])
@pytest.mark.parametrize(
    "cmd",
    [
        "cat ../sibling/file",
        "ls ../",
        "make -C sub/..",
        "ls src/../../x",
        "cd ..",
        "ls ..",
        "cp x ..",
        "pushd ..",
        "make -C ..",
        "tool --root=..",
        "(ls ..)",
        "ls `echo ..`",
        "cd .. && make",
        'cd -P ".."',
        "cd '..'",
        'tool --root=".."',
        'cd ""..""',
        'cd ".."/x',
        'ls x/".."',
        'cd $(:)".."',
        'cd ".."$(true)',
        "echo ok\ncd ..;make",
        "tool --root=../x",
        "cat .dopflow/runs/x/journal.jsonl",
        "ls ./.dopflow/worktrees",
        "ls '.dopflow/worktrees/lane-1'",
        "find sub/.dopflow/runs",
    ],
)
def test_exec_cmd_leaving_the_worktree_is_an_error(tmp_path: Path, cmd: str, access: str | None) -> None:
    report = _exec_report(tmp_path, cmd, access)
    assert len(report.errors) == 1, report.errors
    assert "module 'run'" in report.errors[0]
    assert f"access '{access or 'worktree-write'}'" in report.errors[0]


@pytest.mark.parametrize(
    "cmd",
    [
        "git log {{base.ref}}..HEAD",
        "git diff {{ base.ref }}...HEAD",
        'git diff "$A".."$B"',
        'git log "{{base.ref}}".."HEAD"',
        "git diff '$A'..'$B'",
        'git diff "$A"..HEAD',
        'git diff HEAD.."$B"',
        'git diff "$A"..',
        'git diff .."$B"',
        "git log a..b a...b HEAD~2.. ..origin/main",
        "git log origin/main..feature/x",
        "go test ./...",
        "echo waiting...",
        "cd ..hidden",
        "ls ..hidden ...",
        "echo {1..5} {{base.ref}}.. HEAD..",
        "# see ../README and .dopflow/runs\ntrue",
        "cat {{base.dir}}/.dopflow/runs/x",
        'cat "$ROOT"/.dopflow/runs/x',
        "cat /srv/repo/.dopflow/worktrees/x",
        "cat .dopflow/policy.yaml",
    ],
)
def test_exec_cmd_staying_put_is_no_error(tmp_path: Path, cmd: str) -> None:
    assert _exec_report(tmp_path, cmd, "read-only").errors == []


@pytest.mark.parametrize("access", ["base-write", "lane-push"])
def test_exec_cmd_with_wider_access_may_leave_the_worktree(tmp_path: Path, access: str) -> None:
    assert _exec_report(tmp_path, "cd .. && cat ../x .dopflow/runs/y", access).errors == []


def _paths_report(tmp_path: Path, cmd: str, paths: dict[str, str]) -> list[str]:
    sub = tmp_path / uuid4().hex
    sub.mkdir()
    wf = _write(
        sub,
        {},
        {"modules": {"run": {"type": "exec", "cmd": cmd, "access": "read-only"}}, "flows": {"build": [{"use": "run"}]}},
    )
    return validate_workflow(load_workflow(wf), wf.parent, PathsSpec.model_validate(paths)).errors


def test_the_runtime_paths_come_from_the_paths_setting(tmp_path: Path) -> None:
    custom = {"runs": "{repo}/.state/runs", "worktrees": "{repo}/.state/lanes"}
    assert len(_paths_report(tmp_path, "cat .state/runs/x", custom)) == 1
    assert len(_paths_report(tmp_path, "ls .state/lanes", custom)) == 1
    assert _paths_report(tmp_path, "cat .dopflow/runs/x", custom) == []
    assert _paths_report(tmp_path, "cat {{base.dir}}/.state/runs/x", custom) == []


def test_a_runtime_path_outside_the_repository_cannot_be_reached_by_a_relative_path(tmp_path: Path) -> None:
    outside = {"runs": "/var/dop/runs", "worktrees": "~/lanes"}
    assert _paths_report(tmp_path, "cat .dopflow/runs/x .dopflow/worktrees/y", outside) == []


def test_dop_validate_reads_the_runtime_paths_from_the_policy_in_effect(tmp_path: Path) -> None:
    wf = _write(
        tmp_path, {}, {"modules": {"run": {"type": "exec", "cmd": "cat .state/runs/x", "access": "read-only"}}, "flows": {"build": [{"use": "run"}]}}
    )
    policy = tmp_path / "policy.yaml"
    policy.write_text("paths:\n  runs: '{repo}/.state/runs'\n", encoding="utf-8")
    assert CliRunner().invoke(app, ["validate", str(wf)]).exit_code == 0
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(policy)])
    assert res.exit_code == 1
    assert ".state/runs" in res.output.replace("\n", " ")
