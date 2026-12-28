"""The source passes mypy in strict mode, and what a plugin imports carries complete type hints."""

from __future__ import annotations

import inspect
import tomllib
import types
from pathlib import Path

import pytest
import yaml

import dopflow
from dopflow import lane_env, protocols
from dopflow.harnesses import base

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_MODULES = [protocols, base, lane_env]


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_the_dev_group_installs_mypy_and_mypy_checks_src_and_the_adapter_packages_strictly():
    pyproject = _pyproject()
    dev = pyproject["dependency-groups"]["dev"]
    assert any(dep.startswith("mypy") for dep in dev)
    config = pyproject["tool"]["mypy"]
    assert config["strict"] is True
    assert config["files"] == [
        "src",
        "packages/dopflow-claude/src",
        "packages/dopflow-agy/src",
        "packages/dopflow-yaml/src",
        "packages/dopflow-backlog-md/src",
        "packages/dopflow-git-worktree/src",
        "packages/dopflow-dir/src",
        "packages/dopflow-pm/src",
        "packages/dopflow-pr-live/src",
        "examples/plugin/src",
    ]


def test_the_package_ships_its_type_hints():
    assert (Path(dopflow.__file__).parent / "py.typed").is_file()


@pytest.mark.parametrize("module", ["gate", "wave-gate", "base-gate"])
def test_the_gate_runs_the_type_check(module):
    workflow = yaml.safe_load((ROOT / "dopflow.yaml").read_text(encoding="utf-8"))
    cmd = workflow["modules"][module]["cmd"]
    if "scripts/gate.sh" in cmd:
        cmd = (ROOT / "scripts" / "gate.sh").read_text(encoding="utf-8")
    assert "mypy" in cmd


def _functions(module: types.ModuleType):
    """Every function and method `module` defines, by qualified name."""
    for name, obj in vars(module).items():
        if getattr(obj, "__module__", None) != module.__name__:
            continue
        if inspect.isfunction(obj):
            yield name, obj
        elif inspect.isclass(obj):
            for attr, member in vars(obj).items():
                func = member.__func__ if isinstance(member, classmethod | staticmethod) else member
                if isinstance(func, property):
                    func = func.fget
                if not inspect.isfunction(func) or func.__module__ != module.__name__:
                    continue  # `Protocol` puts an `__init__` of its own on each protocol
                if not (attr.startswith("__") and attr != "__init__"):
                    yield f"{name}.{attr}", func


@pytest.mark.parametrize("module", PLUGIN_MODULES, ids=lambda m: m.__name__)
def test_every_name_a_plugin_imports_carries_complete_type_hints(module):
    missing = []
    for qualname, func in _functions(module):
        hints = func.__annotations__
        params = [p for p in inspect.signature(func).parameters.values() if p.name not in {"self", "cls"}]
        missing += [f"{qualname}({p.name})" for p in params if p.name not in hints]
        if "return" not in hints:
            missing.append(f"{qualname} -> ?")
    assert not missing, f"unannotated in {module.__name__}: {missing}"
