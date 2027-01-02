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
