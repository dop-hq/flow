"""`dop init`: the starter scaffold, the policy write and the `.gitignore` entries."""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.init import gitignore_text, policy_text
from dopflow.schema import load_policy, load_workflow
from dopflow.validation import validate_workflow


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True, capture_output=True)
    return path.resolve()


def _init(repo: Path, policy: Path, *args: str, input: str | None = None) -> tuple[int, str]:
    res = CliRunner().invoke(app, ["init", "--repo", str(repo), "--policy", str(policy), *args], input=input)
    return res.exit_code, res.output


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _repo(tmp_path / "repo")


@pytest.fixture
def policy(tmp_path: Path) -> Path:
    return tmp_path / "config" / "policy.yaml"


# ------------------------------------------------------------------ scaffold


def test_bare_init_scaffolds_the_starter_under_dot_dopflow(repo: Path, policy: Path) -> None:
    code, out = _init(repo, policy, "--yes")
    assert code == 0, out
    for name in ("workflow.yaml", "yard-tui.toml", "prompts/implement.md", "prompts/review.md"):
        assert (repo / ".dopflow" / name).is_file(), name


def test_the_scaffolded_workflow_validates(repo: Path, policy: Path) -> None:
    assert _init(repo, policy, "--yes")[0] == 0
    path = repo / ".dopflow" / "workflow.yaml"
    wf = load_workflow(path)
    assert validate_workflow(wf, path.parent).errors == []
    res = CliRunner().invoke(app, ["validate", str(path)])
    assert res.exit_code == 0, res.output
    assert "workflow ok" in res.output


def test_a_custom_directory_keeps_prompts_and_yard_tui_cwd_matching(repo: Path, policy: Path) -> None:
    code, out = _init(repo, policy, "--yes", "--dir", "ci/dop")
    assert code == 0, out
    assert (repo / "ci/dop/workflow.yaml").is_file()
    manifest = tomllib.loads((repo / "ci/dop/yard-tui.toml").read_text(encoding="utf-8"))
    assert (repo / "ci/dop" / manifest["yard-tui"]["cwd"]).resolve() == repo
    assert manifest["yard-tui"]["cwd"] == "../.."
    path = repo / "ci/dop/workflow.yaml"
    assert validate_workflow(load_workflow(path), path.parent).errors == []


def test_each_path_can_be_placed_on_its_own(repo: Path, policy: Path) -> None:
    code, out = _init(
        repo, policy, "--yes", "--workflow", "flows/build.yaml", "--prompts-dir", "flows/p", "--yard-tui", "ops/console.toml"
    )
    assert code == 0, out
    path = repo / "flows" / "build.yaml"
    assert (repo / "flows/p/implement.md").is_file()
    assert (repo / "ops/console.toml").is_file()
    assert validate_workflow(load_workflow(path), path.parent).errors == []
    manifest = tomllib.loads((repo / "ops/console.toml").read_text(encoding="utf-8"))
    assert manifest["yard-tui"]["cwd"] == ".."
    assert not (repo / ".dopflow" / "workflow.yaml").exists()


def test_no_yard_tui_skips_the_manifest(repo: Path, policy: Path) -> None:
    assert _init(repo, policy, "--yes", "--no-yard-tui")[0] == 0
    assert not (repo / ".dopflow" / "yard-tui.toml").exists()
    assert (repo / ".dopflow" / "workflow.yaml").is_file()


@pytest.mark.skipif(shutil.which("yard-tui") is None, reason="yard-tui is not installed")
def test_yard_tui_check_passes_on_the_manifest(repo: Path, policy: Path) -> None:
    assert _init(repo, policy, "--yes", "--dir", "ci/dop")[0] == 0
    manifest = repo / "ci/dop/yard-tui.toml"
    res = subprocess.run(["yard-tui", "--check", "--manifest", str(manifest)], check=False, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr


def test_the_yard_tui_views_match_the_example_manifest() -> None:
    from dopflow.init import STARTER

    starter = (STARTER / "yard-tui.toml").read_text(encoding="utf-8")
    example = (Path(__file__).resolve().parent.parent / "examples" / "yard-tui.toml").read_text(encoding="utf-8")
    assert starter[starter.index("[[views]]") :] == example[example.index("[[views]]") :]


# ------------------------------------------------------------------ safety


def test_existing_files_are_never_overwritten_without_force(repo: Path, policy: Path) -> None:
    (repo / ".dopflow").mkdir()
    (repo / ".dopflow" / "workflow.yaml").write_text("mine\n", encoding="utf-8")
    code, out = _init(repo, policy, "--yes")
    assert code == 1
    assert "workflow.yaml" in out and "--force" in out
    assert (repo / ".dopflow" / "workflow.yaml").read_text(encoding="utf-8") == "mine\n"
    # nothing else was written either
    assert not (repo / ".dopflow" / "yard-tui.toml").exists()
    assert not policy.exists()
    assert not (repo / ".gitignore").exists()


def test_force_overwrites_the_scaffold_files(repo: Path, policy: Path) -> None:
    (repo / ".dopflow").mkdir()
    (repo / ".dopflow" / "workflow.yaml").write_text("mine\n", encoding="utf-8")
    code, out = _init(repo, policy, "--yes", "--force")
    assert code == 0, out
    assert "overwrite" in out
    assert "starter" in (repo / ".dopflow" / "workflow.yaml").read_text(encoding="utf-8")


def test_dry_run_prints_the_plan_and_writes_nothing(repo: Path, policy: Path) -> None:
    code, out = _init(repo, policy, "--yes", "--dry-run")
    assert code == 0, out
    assert "would create" in out and "workflow.yaml" in out and "would create " + str(policy) in out
    assert "paths.runs = {repo}/.dopflow/runs" in out
    assert ".dopflow/runs/" in out and ".gitignore" in out
    assert not (repo / ".dopflow").exists()
    assert not (repo / ".gitignore").exists()
    assert not policy.exists()


def test_dry_run_with_an_existing_file_still_lists_the_refusal(repo: Path, policy: Path) -> None:
    (repo / ".dopflow").mkdir()
    (repo / ".dopflow" / "workflow.yaml").write_text("mine\n", encoding="utf-8")
    code, out = _init(repo, policy, "--yes", "--dry-run")
    assert code == 1 and "already exists" in out


# ------------------------------------------------------------------ policy


def test_init_creates_the_policy_with_the_defaults_under_yes(repo: Path, policy: Path) -> None:
    assert _init(repo, policy, "--yes")[0] == 0
    data = yaml.safe_load(policy.read_text(encoding="utf-8"))
    assert data == {
        "paths": {
            "runs": "{repo}/.dopflow/runs",
            "worktrees": "{repo}/.dopflow/worktrees",
            "feedback": "{repo}/docs/evaluations/feedback.jsonl",
            "findings": "{repo}/.dopflow/findings.jsonl",
            "evaluations": "{repo}/docs/evaluations",
            "expectations": "{checkout}/.dopflow/expectations",
            "audit": "{repo}/.dopflow/audit",
            "audit_checks": "{repo}/.dopflow/audit/checks",
        }
    }
    # a policy that sets only paths loads whole
    assert load_policy(policy).paths.runs == "{repo}/.dopflow/runs"


def test_init_asks_for_both_paths_and_offers_the_defaults(repo: Path, policy: Path) -> None:
    code, out = _init(repo, policy, input="\n/srv/lanes\n\n\n/srv/eval\n\n/srv/audit\n\n")
    assert code == 0, out
    assert "paths.runs" in out and "{repo}/.dopflow/runs" in out
    assert "paths.feedback" in out and "paths.findings" in out and "paths.evaluations" in out and "paths.expectations" in out
    assert "{checkout}/.dopflow/expectations" in out
    assert "paths.audit" in out and "paths.audit_checks" in out
    assert yaml.safe_load(policy.read_text())["paths"] == {
        "runs": "{repo}/.dopflow/runs",
        "worktrees": "/srv/lanes",
        "feedback": "{repo}/docs/evaluations/feedback.jsonl",
        "findings": "{repo}/.dopflow/findings.jsonl",
        "evaluations": "/srv/eval",
        "expectations": "{checkout}/.dopflow/expectations",
        "audit": "/srv/audit",
        "audit_checks": "{repo}/.dopflow/audit/checks",
    }


def test_flags_answer_the_evaluation_paths(repo: Path, policy: Path) -> None:
    code, out = _init(
        repo,
        policy,
        "--yes",
        "--feedback-file",
        "~/evals/{repo}/feedback.jsonl",
        "--evaluations-dir",
        "{repo}/reports",
        "--expectations-dir",
        "{repo}/.dopflow/promises",
        "--audit-dir",
        "{repo}/audit",
        "--audit-checks-dir",
        "{repo}/audit/done",
    )
    assert code == 0, out
    paths = yaml.safe_load(policy.read_text())["paths"]
    assert paths["feedback"] == "~/evals/{repo}/feedback.jsonl"
    assert paths["evaluations"] == "{repo}/reports"
    assert paths["expectations"] == "{repo}/.dopflow/promises"
    assert (paths["audit"], paths["audit_checks"]) == ("{repo}/audit", "{repo}/audit/done")


def test_evaluation_paths_are_no_runtime_directories_for_gitignore(repo: Path, policy: Path) -> None:
    assert _init(repo, policy, "--yes")[0] == 0
    lines = (repo / ".gitignore").read_text().splitlines()
    assert ".dopflow/runs/" in lines and ".dopflow/worktrees/" in lines
    assert not any("expectations" in ln or "evaluations" in ln for ln in lines)


def test_flags_answer_without_asking(repo: Path, policy: Path) -> None:
    code, out = _init(repo, policy, "--yes", "--runs-dir", "{repo}/.state/runs", "--worktrees-dir", "~/lanes/{repo}")
    assert code == 0, out
    paths = yaml.safe_load(policy.read_text())["paths"]
    assert (paths["runs"], paths["worktrees"]) == ("{repo}/.state/runs", "~/lanes/{repo}")


def test_init_keeps_the_rest_of_the_policy_and_its_comments(repo: Path, policy: Path) -> None:
    policy.parent.mkdir(parents=True)
    original = (
        "# my machine\nversion: 1\n\naccounts:\n  a:  # the main one\n    harness: claude\n"
        "    max_concurrent: 1\n\nroutes:\n  task: [a]\n  review: [a]\n  repair: [a]\n# tail comment\n"
    )
    policy.write_text(original, encoding="utf-8")
    assert _init(repo, policy, "--yes")[0] == 0
    text = policy.read_text(encoding="utf-8")
    assert text.startswith(original)
    assert text.endswith(
        'paths:\n  runs: "{repo}/.dopflow/runs"\n  worktrees: "{repo}/.dopflow/worktrees"\n'
        '  feedback: "{repo}/docs/evaluations/feedback.jsonl"\n  findings: "{repo}/.dopflow/findings.jsonl"\n'
        '  evaluations: "{repo}/docs/evaluations"\n'
        '  expectations: "{checkout}/.dopflow/expectations"\n'
        '  audit: "{repo}/.dopflow/audit"\n  audit_checks: "{repo}/.dopflow/audit/checks"\n'
    )
    load_policy(policy)


def test_init_sets_the_keys_inside_an_existing_paths_block(repo: Path, policy: Path) -> None:
    policy.parent.mkdir(parents=True)
    policy.write_text(
        "version: 1\npaths:\n  # where the journals go\n  runs: /old/runs  # keep\nlocks:\n  base: 1\n", encoding="utf-8"
    )
    assert _init(repo, policy, "--yes", "--runs-dir", "/new/runs")[0] == 0
    text = policy.read_text(encoding="utf-8")
    assert "# where the journals go" in text
    assert "locks:\n  base: 1\n" in text
    assert yaml.safe_load(text) == {
        "version": 1,
        "paths": {
            "runs": "/new/runs",
            "worktrees": "{repo}/.dopflow/worktrees",
            "feedback": "{repo}/docs/evaluations/feedback.jsonl",
            "findings": "{repo}/.dopflow/findings.jsonl",
            "evaluations": "{repo}/docs/evaluations",
            "expectations": "{checkout}/.dopflow/expectations",
            "audit": "{repo}/.dopflow/audit",
            "audit_checks": "{repo}/.dopflow/audit/checks",
        },
        "locks": {"base": 1},
    }


def test_the_existing_paths_are_the_defaults_offered(repo: Path, policy: Path) -> None:
    policy.parent.mkdir(parents=True)
    policy.write_text(
        "paths:\n  runs: /kept/runs\n  worktrees: /kept/lanes\n  feedback: /kept/fb.jsonl\n"
        "  findings: /kept/findings.jsonl\n"
        "  evaluations: /kept/ev\n  expectations: /kept/ex\n  audit: /kept/au\n  audit_checks: /kept/au/checks\n",
        encoding="utf-8",
    )
    before = policy.read_text(encoding="utf-8")
    code, out = _init(repo, policy, "--yes")
    assert code == 0, out
    assert policy.read_text(encoding="utf-8") == before
    assert "already sets these paths" in out


def test_a_flow_style_paths_is_refused_and_nothing_is_written(repo: Path, policy: Path) -> None:
    policy.parent.mkdir(parents=True)
    policy.write_text("paths: {runs: /x}\n", encoding="utf-8")
    code, out = _init(repo, policy, "--yes")
    assert code == 1 and "flow style" in out.replace("\n", " ")
    assert policy.read_text(encoding="utf-8") == "paths: {runs: /x}\n"
    assert not (repo / ".dopflow").exists()


def test_an_unknown_placeholder_in_an_answer_is_refused(repo: Path, policy: Path) -> None:
    code, out = _init(repo, policy, "--yes", "--runs-dir", "{branch}/runs")
    assert code == 1 and "{branch}" in out.replace("\n", " ")
    assert not policy.exists()


def test_policy_text_edits_on_the_lines() -> None:
    values = {"runs": "{repo}/r", "worktrees": "{repo}/w"}
    assert policy_text(None, values) == 'paths:\n  runs: "{repo}/r"\n  worktrees: "{repo}/w"\n'
    assert policy_text("version: 1", values).startswith("version: 1\n\npaths:\n")
    assert policy_text("paths:\nversion: 1\n", values) == (
        'paths:\n  runs: "{repo}/r"\n  worktrees: "{repo}/w"\nversion: 1\n'
    )
    with pytest.raises(TypeError):
        policy_text("- a\n", values)


# ------------------------------------------------------------------ gitignore


def test_gitignore_gets_only_the_runtime_directories(repo: Path, policy: Path) -> None:
    (repo / ".gitignore").write_text("*.pyc", encoding="utf-8")
    assert _init(repo, policy, "--yes")[0] == 0
    lines = (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines == ["*.pyc", ".dopflow/runs/", ".dopflow/worktrees/"]
    assert ".dopflow/" not in lines
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    tracked = subprocess.run(["git", "ls-files"], check=False, cwd=repo, capture_output=True, text=True).stdout.split()
    assert ".dopflow/workflow.yaml" in tracked and ".dopflow/yard-tui.toml" in tracked


def test_gitignore_is_not_written_twice(repo: Path, policy: Path) -> None:
    assert _init(repo, policy, "--yes")[0] == 0
    assert _init(repo, policy, "--yes", "--force")[0] == 0
    assert (repo / ".gitignore").read_text(encoding="utf-8") == ".dopflow/runs/\n.dopflow/worktrees/\n"


def test_a_directory_outside_the_repository_is_not_ignored(repo: Path, policy: Path, tmp_path: Path) -> None:
    code, out = _init(repo, policy, "--yes", "--runs-dir", str(tmp_path / "elsewhere"))
    assert code == 0, out
    assert (repo / ".gitignore").read_text(encoding="utf-8") == ".dopflow/worktrees/\n"


def test_a_directory_that_is_no_git_repository_gets_no_gitignore(tmp_path: Path, policy: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _init(plain, policy, "--yes")[0] == 0
    assert not (plain / ".gitignore").exists()


def test_a_gitignore_that_ignores_dopflow_whole_is_warned_about_and_left(repo: Path, policy: Path) -> None:
    (repo / ".gitignore").write_text(".dopflow/\n", encoding="utf-8")
    code, out = _init(repo, policy, "--yes")
    assert code == 0, out
    assert "ignores .dopflow/ whole" in out.replace("\n", " ")
    assert (repo / ".gitignore").read_text(encoding="utf-8").startswith(".dopflow/\n")


def test_gitignore_text_matches_an_entry_with_a_leading_slash() -> None:
    assert gitignore_text("/.dopflow/runs/\n", [".dopflow/runs/"]) is None


def test_init_in_a_linked_worktree_ignores_the_runtime_directories_there(tmp_path: Path, policy: Path) -> None:
    main = _repo(tmp_path / "main")
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "--allow-empty", "-m", "i"],
        cwd=main,
        check=True,
        capture_output=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "s", str(linked)], cwd=main, check=True, capture_output=True)
    assert _init(linked, policy, "--yes")[0] == 0
    assert (linked / ".gitignore").read_text(encoding="utf-8") == ".dopflow/runs/\n.dopflow/worktrees/\n"


def test_a_scaffold_validates_and_plans_under_the_policy_init_wrote(repo: Path, policy: Path) -> None:
    assert _init(repo, policy, "--yes")[0] == 0
    workflow = str(repo / ".dopflow" / "workflow.yaml")
    res = CliRunner().invoke(app, ["validate", workflow, "--policy", str(policy)])
    assert res.exit_code == 0, res.output
    res = CliRunner().invoke(app, ["plan", workflow, "--repo", str(repo), "--policy", str(policy), "--harness", "claude"])
    assert res.exit_code == 0, res.output
    assert "Harness: claude" in res.output
