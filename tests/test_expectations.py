"""Expectation files: the schema `dop validate` checks, and the range `dop expectations` resolves for a wave run."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.expectations import (
    COLLECTOR_METRICS,
    expectations_dir,
    glob_match,
    load_expectations,
    main_checkout,
)
from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent, UnitRunStartedEvent

runner = CliRunner()


def git(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    import os

    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env={**os.environ, **env}
    ).stdout.strip()


def commit(repo: Path, message: str, files: dict[str, str] | None = None) -> str:
    for rel, text in (files or {}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def expectation_text(id_: str = "exp-001", **over: Any) -> str:
    front: dict[str, Any] = {
        "id": id_,
        "touches": ["prompts/review.md", "dopflow-dev#build/review"],
        "expects": [{"metric": "cost_total_usd", "direction": "down", "baseline": 12.5}],
        "questions": ["Did the review find less?"],
        "review_after": 2,
        "status": "open",
        **over,
    }
    import yaml

    return f"---\n{yaml.safe_dump(front, sort_keys=False)}---\nThe review prompt is shorter.\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, "init", {"README": "x", ".gitignore": ".dopflow/runs/\n"})
    return r


def wave(runs: Path, run_id: str, base: str, fingerprints: dict[str, str], *, workflow: str = "dopflow-dev") -> None:
    """A wave run journal with one unit run whose nodes carry `fingerprints`."""
    EventJournal(runs / run_id).append(
        RunStartedEvent(run_id=run_id, workflow=workflow, entry="wave", base_commit=base, wave_units=["TASK-1"])
    )
    unit_id = run_id[:-4] + "ffff"
    EventJournal(runs / run_id).append(
        UnitRunStartedEvent(node_id="wave/lanes", unit="TASK-1", run_id=unit_id, lane="lane-TASK-1")
    )
    unit = EventJournal(runs / unit_id)
    unit.append(RunStartedEvent(run_id=unit_id, workflow=workflow, entry="build", base_commit=base, wave_run=run_id))
    for node, fp in fingerprints.items():
        flow, step = node.split("/")
        unit.append(
            NodeStartedEvent(node_id=node, flow=flow, step_id=step, module=step, node_type="exec", task_id=unit_id, attempt=1, fingerprint=fp)
        )


# ------------------------------------------------------------------ schema


def write(repo: Path, name: str, text: str) -> Path:
    path = repo / ".dopflow" / "expectations" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def problems(repo: Path) -> list[tuple[str, str, str]]:
    return [(p.file, p.field, p.message) for p in load_expectations(expectations_dir(repo))[1]]


def test_a_valid_file_loads(repo: Path) -> None:
    write(repo, "exp-001.md", expectation_text())
    loaded, bad = load_expectations(expectations_dir(repo))
    assert bad == [] and [x.expectation.id for x in loaded] == ["exp-001"]


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"touches": []}, "touches"),
        ({"expects": []}, "expects"),
        ({"review_after": 0}, "review_after"),
        ({"status": "done"}, "status"),
        ({"expects": [{"metric": "cost_total_usd", "direction": "sideways"}]}, "expects[0].direction"),
        ({"expects": [{"metric": "cost_total_usd"}]}, "expects[0].direction"),
        ({"touches": ["../outside"]}, "touches"),
        ({"touches": ["wf#"]}, "touches"),
        ({"surprise": 1}, "surprise"),
        ({"status": "rejected"}, "frontmatter"),
        ({"reason": "because"}, "frontmatter"),
    ],
)
def test_a_field_error_names_the_file_and_the_field(repo: Path, over: dict[str, Any], field: str) -> None:
    write(repo, "exp-001.md", expectation_text(**over))
    found = problems(repo)
    assert found and all(f == "exp-001.md" for f, _, _ in found)
    assert field in {fld for _, fld, _ in found}


def test_a_rejected_expectation_holds_a_reason(repo: Path) -> None:
    write(repo, "exp-001.md", expectation_text(status="rejected", reason="the gate already covers it"))
    loaded, bad = load_expectations(expectations_dir(repo))
    assert bad == [] and loaded[0].expectation.reason == "the gate already covers it"


def test_an_unknown_metric_is_named(repo: Path) -> None:
    write(repo, "exp-001.md", expectation_text(expects=[{"metric": "vibes", "direction": "up"}]))
    [(file, field, message)] = problems(repo)
    assert (file, field) == ("exp-001.md", "expects[0].metric")
    assert "vibes" in message


def test_a_command_line_is_no_metric(repo: Path) -> None:
    write(repo, "exp-001.md", expectation_text(expects=[{"metric": "uv run x --y", "direction": "up"}]))
    assert problems(repo)[0][1] == "expects[0].metric"


def test_a_plugin_registered_metric_is_known(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dopflow.expectations as mod

    class Ep:
        name = "measure-integration-lane"

    monkeypatch.setattr(mod, "entry_points", lambda group: [Ep()] if group == mod.METRICS_GROUP else [])
    write(repo, "exp-001.md", expectation_text(expects=[{"metric": "measure-integration-lane", "direction": "down"}]))
    assert problems(repo) == []


def test_the_id_matches_the_file_name(repo: Path) -> None:
    write(repo, "exp-002.md", expectation_text("exp-001"))
    assert problems(repo)[0][:2] == ("exp-002.md", "id")


def test_a_file_without_frontmatter_is_named(repo: Path) -> None:
    write(repo, "exp-001.md", "no frontmatter\n")
    assert problems(repo)[0][:2] == ("exp-001.md", "frontmatter")


def test_collector_metrics_are_figures_the_collector_summary_has() -> None:
    source = Path(".claude/skills/evaluate-wave/scripts/collect.py").read_text(encoding="utf-8")
    for name in COLLECTOR_METRICS:
        assert f'"{name.split(".")[0]}"' in source, name


# ------------------------------------------------------------------ where


def test_the_expectations_directory_is_the_current_checkouts(repo: Path, tmp_path: Path) -> None:
    lane = tmp_path / "lane"
    git(repo, "worktree", "add", "-q", str(lane), "-b", "lane")
    assert main_checkout(lane) == repo.resolve()
    assert expectations_dir(lane) == lane.resolve() / ".dopflow" / "expectations"
    # a policy that explicitly names {repo} still points at the main checkout
    policy = tmp_path / "policy.yaml"
    policy.write_text("paths:\n  expectations: '{repo}/.dopflow/expectations'\n", encoding="utf-8")
    assert expectations_dir(lane, policy) == repo.resolve() / ".dopflow" / "expectations"


def test_worktree_validate_and_expectations_read_from_the_worktree(repo: Path, tmp_path: Path) -> None:
    lane = tmp_path / "lane"
    git(repo, "worktree", "add", "-q", str(lane), "-b", "lane")
    # commit an expectation only on the lane branch; the main checkout does not have it
    c_exp = commit(lane, "add lane expectation", {".dopflow/expectations/exp-lane.md": expectation_text("exp-lane")})
    runs = repo / ".dopflow" / "runs"
    wave(runs, "20261202-1000-bbbb", c_exp, {"build/review": "fp1"})

    wf = lane / "wf.yaml"
    wf.write_text(
        "version: 1\nname: wf\nentry: main\nmodules:\n  go: {type: exec, cmd: 'true'}\nflows:\n  main: [{id: go, use: go}]\n",
        encoding="utf-8",
    )
    out = runner.invoke(app, ["validate", str(wf), "--repo", str(lane)])
    assert out.exit_code == 0, out.output
    assert f"expectations ok: 1 in {lane.resolve() / '.dopflow' / 'expectations'}" in out.output.replace("\n", "")

    res = json.loads(runner.invoke(app, ["expectations", "--repo", str(lane), "--json"]).stdout)
    assert [e["id"] for e in res["added"]] == ["exp-lane"]
    assert res["added"][0]["start_commit"] == c_exp
    assert res["added"][0]["file"] == ".dopflow/expectations/exp-lane.md"


def test_outside_git_the_directory_is_under_the_given_path(tmp_path: Path) -> None:
    assert expectations_dir(tmp_path) == tmp_path.resolve() / ".dopflow" / "expectations"


# ------------------------------------------------------------------ globs


@pytest.mark.parametrize(
    ("pattern", "path", "hit"),
    [
        ("prompts/review.md", "prompts/review.md", True),
        ("prompts/*.md", "prompts/review.md", True),
        ("prompts/*.md", "prompts/sub/review.md", False),
        ("prompts/**", "prompts/sub/review.md", True),
        ("prompts/", "prompts/sub/review.md", True),
        ("**/gate.py", "src/x/gate.py", True),
        ("**/gate.py", "gate.py", True),
        ("src/?.py", "src/ab.py", False),
    ],
)
def test_glob_match(pattern: str, path: str, hit: bool) -> None:
    assert glob_match(pattern, path) is hit


# ------------------------------------------------------------------ the wave range


def wave_repo(repo: Path) -> tuple[Path, dict[str, str]]:
    """Two waves: wave 1 on `c1`, wave 2 on `c3`; exp-001 is added between them, exp-000 before wave 1."""
    runs = repo / ".dopflow" / "runs"
    write(repo, "exp-000.md", expectation_text("exp-000", touches=["old/**"]))
    c1 = commit(repo, "first")
    wave(runs, "20261201-1000-aaaa", c1, {"build/review": "fp1", "build/gate": "g1"})
    c2 = commit(repo, "second", {"prompts/review.md": "v2"})
    write(repo, "exp-001.md", expectation_text("exp-001"))
    c3 = commit(repo, "third", {"src/other.py": "x", "prompts/extra.md": "e"})
    wave(runs, "20261202-1000-bbbb", c3, {"build/review": "fp2", "build/gate": "g1", "build/new": "n1"})
    return runs, {"c1": c1, "c2": c2, "c3": c3}


def test_the_range_lists_added_and_open_expectations_with_their_start_commit(repo: Path) -> None:
    runs, c = wave_repo(repo)
    result = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert result["run"] == "20261202-1000-bbbb"
    assert result["previous_run"] == "20261201-1000-aaaa"
    assert [e["id"] for e in result["added"]] == ["exp-001"]
    assert result["added"][0]["start_commit"] == c["c3"]
    assert [e["id"] for e in result["open"]] == ["exp-000", "exp-001"]
    assert result["open"][0]["start_commit"] == c["c1"]


def test_an_expectation_added_after_the_wave_belongs_to_a_later_one(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    write(repo, "exp-002.md", expectation_text("exp-002"))
    commit(repo, "later")
    result = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert "exp-002" not in {e["id"] for e in result["open"]}


def test_a_closed_expectation_is_listed_only_where_it_was_added(repo: Path) -> None:
    runs = repo / ".dopflow" / "runs"
    write(repo, "exp-000.md", expectation_text("exp-000", status="kept"))
    c1 = commit(repo, "first")
    wave(runs, "20261201-1000-aaaa", c1, {"build/review": "fp1"})
    first = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert [e["id"] for e in first["added"]] == ["exp-000"] and first["open"] == []
    c2 = commit(repo, "second", {"X": "x"})
    wave(runs, "20261202-1000-bbbb", c2, {"build/review": "fp1"})
    second = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert second["added"] == [] and second["open"] == []


def test_a_file_git_does_not_know_yet_is_listed_apart(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    write(repo, "exp-009.md", expectation_text("exp-009"))
    result = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert result["uncommitted"] == ["exp-009"]


def test_verdict_lines_count_toward_the_review(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    path = repo / ".dopflow" / "expectations" / "exp-000.md"
    path.write_text(path.read_text() + "Verdict 20261201-1000-aaaa: kept so far (m)\nVerdict 20261202-1000-bbbb: same\n")
    result = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    old = next(e for e in result["open"] if e["id"] == "exp-000")
    assert old["verdicts"] == ["20261201-1000-aaaa", "20261202-1000-bbbb"] and old["due"] is True


def test_changed_nodes_and_unannounced_changes(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    result = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert result["changed_nodes"] == [
        {"node": "dopflow-dev#build/new", "change": "added"},
        {"node": "dopflow-dev#build/review", "change": "changed"},
    ]
    # exp-001 names build/review and prompts/review.md; the new node, src/other.py and prompts/extra.md are unannounced
    assert result["unannounced"]["nodes"] == ["dopflow-dev#build/new"]
    assert set(result["unannounced"]["paths"]) == {"src/other.py", "prompts/extra.md"}
    assert ".dopflow/expectations/exp-001.md" not in result["changed_paths"]


def test_unannounced_changes_never_fail(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    out = runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo)])
    assert out.exit_code == 0
    assert "unannounced node: dopflow-dev#build/new" in out.stdout


def test_the_first_wave_has_no_range_to_compare(repo: Path) -> None:
    runs = repo / ".dopflow" / "runs"
    write(repo, "exp-000.md", expectation_text("exp-000"))
    c1 = commit(repo, "first")
    wave(runs, "20261201-1000-aaaa", c1, {"build/review": "fp1"})
    result = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert result["previous_run"] is None and result["changed_nodes"] == [] and result["unannounced"] == {"nodes": [], "paths": []}
    assert [e["id"] for e in result["added"]] == ["exp-000"]


def test_a_named_run_is_resolved(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    result = json.loads(runner.invoke(app, ["expectations", "20261201-1000-aaaa", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert result["previous_run"] is None


def test_a_run_that_is_no_wave_fails(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    out = runner.invoke(app, ["expectations", "20269999-0000-zzzz", "--runs-dir", str(runs), "--repo", str(repo)])
    assert out.exit_code == 1


def test_invalid_files_are_reported_beside_the_range(repo: Path) -> None:
    runs, _ = wave_repo(repo)
    write(repo, "exp-bad.md", "nothing\n")
    result = json.loads(runner.invoke(app, ["expectations", "--runs-dir", str(runs), "--repo", str(repo), "--json"]).stdout)
    assert result["invalid"][0]["file"] == "exp-bad.md"


# ------------------------------------------------------------------ dop validate


def test_validate_names_file_and_field_of_a_bad_expectation(repo: Path) -> None:
    wf = Path("dopflow.yaml")
    write(repo, "exp-001.md", expectation_text(expects=[{"metric": "vibes", "direction": "up"}]))
    out = runner.invoke(app, ["validate", str(wf), "--repo", str(repo)])
    assert out.exit_code == 1
    assert "exp-001.md: expects[0].metric" in out.output.replace("\n", " ")


def test_validate_accepts_good_expectations(repo: Path) -> None:
    wf = Path("dopflow.yaml")
    write(repo, "exp-001.md", expectation_text())
    out = runner.invoke(app, ["validate", str(wf), "--repo", str(repo)])
    assert out.exit_code == 0, out.output
    assert "expectations ok" in out.output


def test_gitignore_ignores_runtime_directories_only() -> None:
    lines = Path(".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".dopflow/" not in lines
    assert {".dopflow/runs/", ".dopflow/worktrees/"} <= set(lines)


def test_the_runs_directory_comes_from_the_policy(repo: Path, tmp_path: Path) -> None:
    runs, _ = wave_repo(repo)
    policy = tmp_path / "policy.yaml"
    policy.write_text(f"paths:\n  runs: {runs}\n", encoding="utf-8")
    out = runner.invoke(app, ["expectations", "--repo", str(repo), "--policy", str(policy), "--json"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout)["run"] == "20261202-1000-bbbb"
