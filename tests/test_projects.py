"""Tests for `~/.config/dop/projects.toml` parsing, validation, and `dop projects` CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.projects import DOP_PROJECTS_ENV, ProjectsError, load_projects, parse_projects

runner = CliRunner()


def _mk_project_dirs(base: Path, name: str) -> dict[str, Path]:
    root = base / name
    code = root / "code"
    home = root / "home"
    board = home / ".backlog"
    runs = root / "work" / "runs"
    lanes = root / "work" / "lanes"
    checks = root / "work" / "checks"
    handoffs = home / "handoffs"
    for d in (code, home, board, runs, lanes, checks, handoffs):
        d.mkdir(parents=True, exist_ok=True)
    workflow = code / "dopflow.yaml"
    workflow.write_text("name: demo\n", encoding="utf-8")
    return {
        "root": root,
        "code": code,
        "home": home,
        "board": board,
        "runs": runs,
        "lanes": lanes,
        "checks": checks,
        "handoffs": handoffs,
        "workflow": workflow,
    }


def _sample_toml(alpha: dict[str, Path], beta: dict[str, Path]) -> str:
    return f"""\
plugins = ["shared-plugin"]

[projects.alpha]
root = "{alpha['root']}"
folder = "{alpha['code']}"
runs = ["{alpha['runs']}"]
lanes = ["{alpha['lanes']}"]
checks = ["{alpha['checks']}"]
automation = ["{alpha['root']}/work/auto/gate-"]
handoffs = "{alpha['handoffs']}"
plugins = ["alpha-plugin"]

[projects.alpha.repos.code]
path = "{alpha['code']}"
workflow = "{alpha['workflow']}"

[projects.alpha.repos.home]
path = "{alpha['home']}"

[projects.alpha.boards.AL]
board = "{alpha['board']}"
repo = "code"

[projects.beta]
runs = ["{beta['runs']}"]
lanes = ["{beta['lanes']}"]

[projects.beta.repos]
main = "{beta['code']}"

[projects.beta.boards]
BE = "{beta['board']}"
"""


def test_load_projects_parses_all_fields_and_expands_globs(tmp_path: Path) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    beta = _mk_project_dirs(tmp_path, "beta")
    auto_runs = alpha["root"] / "work" / "auto" / "flow" / "runs"
    auto_runs.mkdir(parents=True)

    cfg = tmp_path / "projects.toml"
    text = _sample_toml(alpha, beta).replace(
        f'runs = ["{alpha["runs"]}"]',
        f'runs = ["{alpha["runs"]}", "{alpha["root"]}/work/auto/*/runs"]',
    )
    cfg.write_text(text, encoding="utf-8")

    catalog = load_projects(cfg)
    assert catalog.plugins == ("shared-plugin",)
    assert catalog.names() == ("alpha", "beta")

    p_alpha = catalog.by_name("alpha")
    assert p_alpha is not None
    assert p_alpha.root == alpha["root"]
    assert p_alpha.folder == alpha["code"]
    assert p_alpha.handoffs == alpha["handoffs"]
    assert p_alpha.plugins == ("alpha-plugin",)
    assert p_alpha.repos[0].workflow == alpha["workflow"]
    assert p_alpha.boards[0].prefix == "AL"
    assert p_alpha.boards[0].board == alpha["board"]
    assert p_alpha.boards[0].repo == alpha["code"]
    assert p_alpha.runs_dirs() == (alpha["runs"], auto_runs)
    assert p_alpha.lane_dirs() == (alpha["lanes"],)
    assert p_alpha.check_dirs() == (alpha["checks"],)

    p_beta = catalog.by_name("beta")
    assert p_beta is not None
    assert p_beta.root is None
    assert p_beta.folder == beta["code"]
    assert p_beta.boards[0].prefix == "BE"
    assert p_beta.boards[0].repo == beta["code"]


def test_missing_folder_reports_exact_line_number(tmp_path: Path) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    cfg = tmp_path / "projects.toml"
    content = "\n".join(
        [
            "[projects.alpha]",
            f'root = "{alpha["root"]}"',
            "runs = [",
            f'  "{alpha["runs"]}",',
            f'  "{tmp_path / "does-not-exist"}",',
            "]",
            f'repos = {{ code = "{alpha["code"]}" }}',
        ]
    )
    cfg.write_text(content, encoding="utf-8")

    with pytest.raises(ProjectsError) as exc_info:
        load_projects(cfg)

    assert exc_info.value.line == 5
    assert f"{cfg}:5:" in str(exc_info.value)
    assert "does not exist" in str(exc_info.value)


def test_missing_workflow_file_reports_exact_line_number(tmp_path: Path) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    cfg = tmp_path / "projects.toml"
    content = "\n".join(
        [
            "[projects.alpha]",
            "[projects.alpha.repos.code]",
            f'path = "{alpha["code"]}"',
            f'workflow = "{alpha["code"] / "missing.yaml"}"',
        ]
    )
    cfg.write_text(content, encoding="utf-8")

    with pytest.raises(ProjectsError) as exc_info:
        load_projects(cfg)

    assert exc_info.value.line == 4
    assert f"{cfg}:4:" in str(exc_info.value)
    assert "workflow file does not exist" in str(exc_info.value)


def test_duplicate_project_name_reports_line_number(tmp_path: Path) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    cfg = tmp_path / "projects.toml"
    content = "\n".join(
        [
            "[projects.alpha]",
            f'repos = {{ code = "{alpha["code"]}" }}',
            "",
            "[projects.alpha]",
            f'repos = {{ code = "{alpha["code"]}" }}',
        ]
    )
    cfg.write_text(content, encoding="utf-8")

    with pytest.raises(ProjectsError) as exc_info:
        load_projects(cfg)

    assert exc_info.value.line == 4
    assert f"{cfg}:4:" in str(exc_info.value)


def test_duplicate_project_name_differing_only_in_case_reports_line_number(tmp_path: Path) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    cfg = tmp_path / "projects.toml"
    content = "\n".join(
        [
            "[projects.alpha]",
            f'repos = {{ code = "{alpha["code"]}" }}',
            "",
            "[projects.Alpha]",
            f'repos = {{ code = "{alpha["code"]}" }}',
        ]
    )
    cfg.write_text(content, encoding="utf-8")

    with pytest.raises(ProjectsError) as exc_info:
        load_projects(cfg)

    assert exc_info.value.line == 4
    assert "used twice" in str(exc_info.value)
    assert "line 1" in str(exc_info.value)


def test_duplicate_task_prefix_across_projects_reports_line_number(tmp_path: Path) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    beta = _mk_project_dirs(tmp_path, "beta")
    cfg = tmp_path / "projects.toml"
    content = "\n".join(
        [
            "[projects.alpha]",
            f'repos = {{ code = "{alpha["code"]}" }}',
            "[projects.alpha.boards.TASK]",
            f'board = "{alpha["board"]}"',
            "",
            "[projects.beta]",
            f'repos = {{ code = "{beta["code"]}" }}',
            "[projects.beta.boards.task]",
            f'board = "{beta["board"]}"',
        ]
    )
    cfg.write_text(content, encoding="utf-8")

    with pytest.raises(ProjectsError) as exc_info:
        load_projects(cfg)

    assert exc_info.value.line == 8
    assert f"{cfg}:8:" in str(exc_info.value)
    assert "used twice" in str(exc_info.value)


def test_unknown_key_reports_line_number(tmp_path: Path) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    cfg = tmp_path / "projects.toml"
    content = "\n".join(
        [
            "[projects.alpha]",
            f'repos = {{ code = "{alpha["code"]}" }}',
            'bogus = "x"',
        ]
    )
    with pytest.raises(ProjectsError) as exc_info:
        parse_projects(content, path=cfg)

    assert exc_info.value.line == 3
    assert "unknown key" in str(exc_info.value)


def test_cli_projects_names_json_check_and_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    beta = _mk_project_dirs(tmp_path, "beta")
    cfg = tmp_path / "projects.toml"
    cfg.write_text(_sample_toml(alpha, beta), encoding="utf-8")
    monkeypatch.setenv(DOP_PROJECTS_ENV, str(cfg))

    res_names = runner.invoke(app, ["projects", "--names"])
    assert res_names.exit_code == 0, res_names.output
    assert json.loads(res_names.stdout) == ["alpha", "beta"]

    res_check = runner.invoke(app, ["projects", "--check"])
    assert res_check.exit_code == 0, res_check.output
    assert "2 projects (alpha, beta)" in res_check.stdout

    res_json = runner.invoke(app, ["projects", "--json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert [p["name"] for p in payload["projects"]] == ["alpha", "beta"]

    bad = tmp_path / "bad.toml"
    bad.write_text(f'[projects.alpha]\nrepos = {{ code = "{tmp_path / "nope"}" }}\n', encoding="utf-8")
    res_bad = runner.invoke(app, ["projects", "--file", str(bad)])
    assert res_bad.exit_code == 1
    assert f"{bad}:2:" in res_bad.output


def _init_git_repo(path: Path) -> None:
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


def _minimal_workflow(path: Path, name: str = "demo") -> Path:
    path.write_text(
        f"""\
version: 1
name: {name}
entry: main
modules:
  echo:
    type: exec
    cmd: "python3 -c 'print(1)'"
flows:
  main:
    - id: step1
      use: echo
""",
        encoding="utf-8",
    )
    return path


def test_resolve_project_in_repo_subfolder_and_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from dopflow.paths import (
        resolve_evaluations_dir,
        resolve_feedback_path,
        resolve_runs_dir,
        resolve_worktrees_dir,
    )
    from dopflow.projects import resolve_project

    alpha = _mk_project_dirs(tmp_path, "alpha")
    evals = alpha["home"] / "evaluations"
    evals.mkdir(parents=True, exist_ok=True)
    _init_git_repo(alpha["code"])
    sub = alpha["code"] / "src" / "pkg"
    sub.mkdir(parents=True)
    wt = tmp_path / "external-wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(wt)], cwd=alpha["code"], check=True)

    cfg = tmp_path / "projects.toml"
    cfg.write_text(
        f"""\
[projects.alpha]
root = "{alpha['root']}"
folder = "{alpha['code']}"
runs = ["{alpha['runs']}"]
lanes = ["{alpha['lanes']}"]
evaluations = "{evals}"
yard = {{ send = true, details = true }}

[projects.alpha.repos.code]
path = "{alpha['code']}"
workflow = "{alpha['workflow']}"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(DOP_PROJECTS_ENV, str(cfg))

    for location in (alpha["code"], sub, wt):
        resolved = resolve_project(location)
        assert resolved is not None
        assert resolved.name == "alpha"
        assert resolved.repo is not None
        assert resolved.repo.name == "code"
        assert resolve_runs_dir(location, None) == alpha["runs"]
        assert resolve_worktrees_dir(location, None) == alpha["lanes"]
        assert resolve_evaluations_dir(location, None) == evals
        assert resolve_feedback_path(location, None) == evals / "feedback.jsonl"

    # Project root itself resolves to alpha (never outside the project)
    resolved_root = resolve_project(alpha["root"])
    assert resolved_root is not None
    assert resolved_root.name == "alpha"
    assert resolve_runs_dir(alpha["root"], None) == alpha["runs"]


def test_two_projects_without_explicit_runs_never_share_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dopflow.paths import resolve_runs_dir, resolve_worktrees_dir

    alpha = _mk_project_dirs(tmp_path, "alpha")
    beta = _mk_project_dirs(tmp_path, "beta")
    policy = tmp_path / "policy.yaml"
    policy.write_text('version: 1\npaths:\n  runs: "{repo}/../work/runs"\n  worktrees: "{repo}/../work/lanes"\n', encoding="utf-8")

    cfg = tmp_path / "projects.toml"
    cfg.write_text(
        f"""\
[projects.alpha]
repos = {{ code = "{alpha['code']}" }}

[projects.beta]
repos = {{ code = "{beta['code']}" }}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(DOP_PROJECTS_ENV, str(cfg))

    runs_a = resolve_runs_dir(alpha["code"], policy)
    runs_b = resolve_runs_dir(beta["code"], policy)
    lanes_a = resolve_worktrees_dir(alpha["code"], policy)
    lanes_b = resolve_worktrees_dir(beta["code"], policy)
    assert runs_a != runs_b
    assert lanes_a != lanes_b
    assert runs_a == alpha["code"] / ".dopflow" / "runs"
    assert runs_b == beta["code"] / ".dopflow" / "runs"


def test_cli_project_flag_wins_workflow_default_and_output_names_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha = _mk_project_dirs(tmp_path, "alpha")
    beta = _mk_project_dirs(tmp_path, "beta")
    _init_git_repo(alpha["code"])
    _init_git_repo(beta["code"])
    _minimal_workflow(alpha["workflow"], name="alpha-wf")
    _minimal_workflow(beta["workflow"], name="beta-wf")

    cfg = tmp_path / "projects.toml"
    cfg.write_text(
        f"""\
[projects.alpha]
root = "{alpha['root']}"
folder = "{alpha['code']}"
runs = ["{alpha['runs']}"]
lanes = ["{alpha['lanes']}"]
yard = true

[projects.alpha.repos.code]
path = "{alpha['code']}"
workflow = "{alpha['workflow']}"

[projects.beta]
root = "{beta['root']}"
folder = "{beta['code']}"
runs = ["{beta['runs']}"]
lanes = ["{beta['lanes']}"]

[projects.beta.repos.code]
path = "{beta['code']}"
workflow = "{beta['workflow']}"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(DOP_PROJECTS_ENV, str(cfg))

    # --project alpha from inside beta wins over beta
    monkeypatch.chdir(beta["code"])
    res_paths = runner.invoke(app, ["paths", "--project", "alpha", "--json"])
    assert res_paths.exit_code == 0, res_paths.output
    assert json.loads(res_paths.stdout)["runs"] == str(alpha["runs"])

    # dop plan without workflow path takes alpha's workflow and names the project
    res_plan = runner.invoke(app, ["plan", "--project", "alpha"])
    assert res_plan.exit_code == 0, res_plan.output
    assert "Project: alpha" in res_plan.output

    # dop status names the project (even when no runs exist yet)
    res_status = runner.invoke(app, ["status", "--project", "alpha"])
    assert res_status.exit_code == 1
    assert "alpha" in res_status.output

    # dop status --json includes project name
    res_status_json = runner.invoke(app, ["status", "--project", "alpha", "--json"])
    assert res_status_json.exit_code == 0, res_status_json.output
    assert json.loads(res_status_json.stdout)["project"] == "alpha"

    # Outside every listed project: dop run without a workflow path starts nothing and says what to do
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    res_outside = runner.invoke(app, ["run"])
    assert res_outside.exit_code == 1
    assert "outside every listed project" in res_outside.output.lower()
    assert "projects.toml" in res_outside.output

    # Outside every listed project WITH an explicit workflow path works as today
    standalone_wf = _minimal_workflow(outside / "custom.yaml", name="standalone")
    res_standalone = runner.invoke(app, ["plan", str(standalone_wf)])
    assert res_standalone.exit_code == 0, res_standalone.output

    # yard_send_projects lists only projects with yard send enabled
    catalog = load_projects(cfg)
    assert [p.name for p in catalog.yard_send_projects()] == ["alpha"]
