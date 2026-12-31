"""The built-in plugins import dopflow only through the public module `dopflow.plugin`."""

import ast
from pathlib import Path

import dopflow.plugin

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "dopflow"

PUBLIC = "dopflow.plugin"
# each built-in plugin, as the modules that ship together in one adapter distribution (ADR-0001
# decision 6); a module may import the modules of its own plugin
BUILTIN_PLUGINS: dict[str, set[str]] = {
    "claude": {"dopflow_claude.harness", "dopflow_claude.usage"},
    "agy": {"dopflow_agy.harness", "dopflow_agy.usage"},
    "yaml": {"dopflow_yaml.provider"},
    "backlog-md": {"dopflow_backlog_md.provider"},
    "git-worktree": {"dopflow_git_worktree.work_index", "dopflow_git_worktree.workspace"},
    "dir": {"dopflow_dir.workspace"},
    "pm": {
        "dopflow_pm.cli",
        "dopflow_pm.config",
        "dopflow_pm.daemon",
        "dopflow_pm.dispatch",
        "dopflow_pm.evidence",
        "dopflow_pm.heartbeat",
        "dopflow_pm.memory",
        "dopflow_pm.notifier",
        "dopflow_pm.redact",
        "dopflow_pm.runs",
        "dopflow_pm.policy_edit",
        "dopflow_pm.setup_wizard",
        "dopflow_pm.slack",
        "dopflow_pm.spool",
    },
    "pr-live": {"dopflow_pr_live.notifier", "dopflow_pr_live.section"},
}
ADAPTER_PACKAGES = ("harnesses",)
CORE_MODULES = {"dopflow.harnesses", "dopflow.harnesses.base"}


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC.parent).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _source_of(module: str) -> Path:
    """The file of a built-in plugin module: an adapter distribution under `packages/`, else `src/`."""
    top, *rest = module.split(".")
    if top.startswith("dopflow_"):
        src = ROOT / "packages" / top.replace("_", "-") / "src" / top
    else:
        src = SRC
    return src.joinpath(*rest).with_suffix(".py")


def _resolve(module: str, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    base = module.split(".")[: -node.level]
    return ".".join(base + ([node.module] if node.module else []))


def private_imports(source: str, module: str, own: set[str]) -> list[str]:
    """Each import of `source` (TYPE_CHECKING ones included) that reaches a dopflow module other
    than `dopflow.plugin` and the modules in `own`."""

    def private(target: str) -> bool:
        if target != "dopflow" and not target.startswith("dopflow."):
            return False
        return target != PUBLIC and target not in own

    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [f"{module}:{node.lineno} imports {a.name}" for a in node.names if private(a.name)]
        elif isinstance(node, ast.ImportFrom):
            target = _resolve(module, node)
            for alias in node.names:
                full = f"{target}.{alias.name}"
                # `from dopflow import plugin` and `from dopflow.harnesses import agy_usage` name a module
                if private(target) and (target == "dopflow" or private(full)) and full != PUBLIC:
                    found.append(f"{module}:{node.lineno} imports {full}")
    return found


def test_builtin_plugins_import_only_the_public_module():
    found = []
    for own in BUILTIN_PLUGINS.values():
        for module in sorted(own):
            path = _source_of(module)
            found += private_imports(path.read_text(), module, own)
    assert not found, "built-in plugins import private dopflow modules:\n" + "\n".join(found)


def test_every_module_of_an_adapter_package_is_a_plugin_or_core():
    plugin_modules = set().union(*BUILTIN_PLUGINS.values())
    for package in ADAPTER_PACKAGES:
        for path in (SRC / package).glob("*.py"):
            module = _module_name(path)
            assert module in plugin_modules | CORE_MODULES, f"{module} belongs to no built-in plugin"


def test_check_flags_a_private_import():
    src = (
        "from typing import TYPE_CHECKING\n"
        "from dopflow.plugin import Task\n"
        "from dopflow.protocols import Task\n"
        "import dopflow.rules\n"
        "from dopflow import schema\n"
        "from ..harnesses.base import ProcessSpawner\n"
        "if TYPE_CHECKING:\n"
        "    from dopflow.schema import WorkflowSpec\n"
    )
    assert private_imports(src, "dopflow.providers.x", {"dopflow.providers.x"}) == [
        "dopflow.providers.x:3 imports dopflow.protocols.Task",
        "dopflow.providers.x:4 imports dopflow.rules",
        "dopflow.providers.x:5 imports dopflow.schema",
        "dopflow.providers.x:6 imports dopflow.harnesses.base.ProcessSpawner",
        "dopflow.providers.x:8 imports dopflow.schema.WorkflowSpec",
    ]


def test_check_allows_the_public_module_and_own_modules():
    src = (
        "from dopflow import plugin\n"
        "import dopflow.plugin\n"
        "from dopflow_agy.usage import AgyUsageReader\n"
        "from .usage import AgyUsageReader\n"
    )
    own = BUILTIN_PLUGINS["agy"]
    assert private_imports(src, "dopflow_agy.harness", own) == []
    assert private_imports("from dopflow.rules import X\n", "dopflow_claude.harness", BUILTIN_PLUGINS["claude"])


def test_every_module_of_an_adapter_distribution_is_listed():
    listed = set().union(*BUILTIN_PLUGINS.values())
    found = set()
    for package in sorted((ROOT / "packages").glob("dopflow-*")):
        top = package.name.replace("-", "_")
        found |= {f"{top}.{path.stem}" for path in (package / "src" / top).glob("*.py") if path.stem != "__init__"}
    assert found == {m for m in listed if m.startswith("dopflow_")}


def test_public_module_exports_every_name_it_lists():
    missing = [name for name in dopflow.plugin.__all__ if not hasattr(dopflow.plugin, name)]
    assert not missing
    assert "provisional" in (dopflow.plugin.__doc__ or "")
