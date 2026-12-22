"""The core names no concrete adapter: plugins reach it through entry points."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "dopflow"

ADAPTER_PACKAGES = ("harnesses",)
SHARED = {"dopflow.harnesses", "dopflow.harnesses.base"}
CONCRETE_PREFIXES = (
    "dopflow.harnesses.",
    "dopflow.providers",
    "dopflow.workspaces",
    "dopflow_claude",
    "dopflow_agy",
    "dopflow_yaml",
    "dopflow_backlog_md",
    "dopflow_git_worktree",
    "dopflow_dir",
    "dopflow_pm",
)
HARNESS_NAMES = {"claude", "agy"}
CONCRETE_HARNESS_MODULES = {"claude", "agy", "agy_usage", "claude_usage"}


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC.parent).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve(module: str, node: ast.ImportFrom, is_pkg: bool) -> str:
    if not node.level:
        return node.module or ""
    base = module.split(".")
    base = base[: len(base) - node.level + (1 if is_pkg else 0)]
    return ".".join(base + ([node.module] if node.module else []))


def _is_concrete(target: str) -> bool:
    if target in SHARED:
        return False
    return target.startswith(CONCRETE_PREFIXES)


def _is_harness_attr(node: ast.expr) -> bool:
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return name in {"harness", "harness_name"}


def violations(source: str, module: str, is_pkg: bool = False) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_concrete(alias.name):
                    found.append(f"{module}:{node.lineno} imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            target = _resolve(module, node, is_pkg)
            for alias in node.names:
                full = f"{target}.{alias.name}"
                if (
                    _is_concrete(target)
                    or (target == "dopflow" and _is_concrete(full))
                    or (target == "dopflow.harnesses" and alias.name in CONCRETE_HARNESS_MODULES)
                ):
                    found.append(f"{module}:{node.lineno} imports {full} (from {target})")
        elif isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if any(_is_harness_attr(o) for o in operands) and any(
                isinstance(o, ast.Constant) and o.value in HARNESS_NAMES for o in operands
            ):
                found.append(f"{module}:{node.lineno} compares a harness name with a literal")
    return found


def _core_files():
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).parts
        if len(rel) > 1 and rel[0] in ADAPTER_PACKAGES:
            continue
        yield path


def test_core_imports_no_concrete_adapter():
    found = []
    for path in _core_files():
        found += violations(path.read_text(), _module_name(path), path.name == "__init__.py")
    assert not found, "core modules reach concrete adapters:\n" + "\n".join(found)


def test_check_names_module_and_import():
    src = (
        "from dopflow.harnesses.claude import ClaudeHarness\nimport dopflow.providers.backlog_md\n"
    )
    assert violations(src, "dopflow.engine.run") == [
        "dopflow.engine.run:1 imports dopflow.harnesses.claude.ClaudeHarness (from dopflow.harnesses.claude)",
        "dopflow.engine.run:2 imports dopflow.providers.backlog_md",
    ]


def test_check_resolves_relative_and_package_imports():
    assert violations("from ..workspaces import git_worktree\n", "dopflow.engine.run")
    assert violations("from .harnesses import agy_usage\n", "dopflow.cli")
    assert violations("if spec.harness == 'claude':\n    pass\n", "dopflow.cli")


def test_check_names_an_import_of_an_adapter_distribution():
    assert violations("import dopflow_agy\nfrom dopflow_claude.harness import ClaudeHarness\n", "dopflow.cli") == [
        "dopflow.cli:1 imports dopflow_agy",
        "dopflow.cli:2 imports dopflow_claude.harness.ClaudeHarness (from dopflow_claude.harness)",
    ]


def test_shared_plumbing_stays_importable():
    src = "from dopflow.harnesses.base import X\nfrom dopflow import protocols, lane_env\nfrom .harnesses import base\n"
    assert violations(src, "dopflow.cli") == []
