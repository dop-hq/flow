"""Each runner adapter, task provider and workspace provider is a distribution of its own in the
uv workspace; `dopflow` offers one extra per package plus `all`, depends on `dopflow-yaml` and
`dopflow-dir`, and holds no adapter module itself (ADR-0001 decision 6)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# extra -> (distribution name, entry-point group, entry-point target)
ADAPTERS = {
    "claude": ("dopflow-claude", "dopflow.harnesses", "dopflow_claude.harness:ClaudeHarness"),
    "agy": ("dopflow-agy", "dopflow.harnesses", "dopflow_agy.harness:AgyHarness"),
    "yaml": ("dopflow-yaml", "dopflow.task_providers", "dopflow_yaml.provider:YamlTaskProvider"),
    "backlog-md": ("dopflow-backlog-md", "dopflow.task_providers", "dopflow_backlog_md.provider:BacklogMdProvider"),
    "git-worktree": (
        "dopflow-git-worktree",
        "dopflow.workspace_providers",
        "dopflow_git_worktree.workspace:GitWorktreeProvider",
    ),
    "dir": ("dopflow-dir", "dopflow.workspace_providers", "dopflow_dir.workspace:DirWorkspaceProvider"),
}
PLUGINS = {"pm": "dopflow-pm", "pr-live": "dopflow-pr-live"}
DEFAULT_DEPS = {"dopflow-yaml", "dopflow-dir"}


def _toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _dep_name(spec: str) -> str:
    return re.split(r"[<>=!~;\s\[]", spec, maxsplit=1)[0].strip().lower()


def test_the_core_holds_no_adapter_modules() -> None:
    src = ROOT / "src" / "dopflow"
    harness_modules = {path.stem for path in (src / "harnesses").glob("*.py")}
    assert harness_modules == {"__init__", "base"}
    assert list((src / "providers").rglob("*.py")) == []
    assert list((src / "workspaces").rglob("*.py")) == []


def test_the_core_registers_no_adapter_entry_points() -> None:
    entry_points = _toml(ROOT / "pyproject.toml")["project"].get("entry-points", {})
    for group in ("dopflow.harnesses", "dopflow.task_providers", "dopflow.workspace_providers"):
        assert group not in entry_points


def test_the_repository_is_a_workspace_of_the_adapter_distributions() -> None:
    root = _toml(ROOT / "pyproject.toml")
    assert root["tool"]["uv"]["workspace"]["members"] == ["packages/*", "examples/plugin"]
    for dist, _, _ in ADAPTERS.values():
        assert root["tool"]["uv"]["sources"][dist] == {"workspace": True}
        assert (ROOT / "packages" / dist / "pyproject.toml").is_file()


def test_dopflow_depends_on_yaml_and_dir_and_offers_all_extra() -> None:
    project = _toml(ROOT / "pyproject.toml")["project"]
    deps = {_dep_name(d) for d in project["dependencies"]}
    assert DEFAULT_DEPS <= deps
    all_extra = project["optional-dependencies"]["all"]
    assert set(all_extra) == {dist for dist, _, _ in ADAPTERS.values()} | set(PLUGINS.values())


@pytest.mark.parametrize("extra", ADAPTERS)
def test_dopflow_offers_each_adapter_as_an_extra(extra: str) -> None:
    dist, _, _ = ADAPTERS[extra]
    assert _toml(ROOT / "pyproject.toml")["project"]["optional-dependencies"][extra] == [dist]


@pytest.mark.parametrize("extra", ADAPTERS)
def test_each_adapter_distribution_registers_its_entry_point(extra: str) -> None:
    dist, group, target = ADAPTERS[extra]
    meta = _toml(ROOT / "packages" / dist / "pyproject.toml")
    assert meta["project"]["name"] == dist
    assert meta["project"]["entry-points"][group] == {extra: target}
    deps = meta["project"]["dependencies"]
    dopflow_deps = [d for d in deps if _dep_name(d) == "dopflow"]
    assert dopflow_deps, f"{dist} must depend on dopflow"
    if dist in DEFAULT_DEPS:
        assert any(any(op in d for op in (">=", "<", "==", "~=")) for d in dopflow_deps), (
            f"{dist} must pin dopflow to the compatible version range"
        )
    package = dist.replace("-", "_")
    assert meta["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [f"src/{package}"]
    assert (ROOT / "packages" / dist / "src" / package / "py.typed").is_file()
