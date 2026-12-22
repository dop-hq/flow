"""Tests for the harness adapter registry and generic --harness CLI help."""

from __future__ import annotations

import inspect
import re

import pytest
from typer.testing import CliRunner

import dopflow.harnesses as harnesses_mod
from dopflow.cli import app
from dopflow.harnesses import (
    available_harnesses,
    build_harness,
    register_harness,
    unregister_harness,
)
from dopflow.protocols import CONTRACT_VERSION


class _DummyHarness:
    contract_version = CONTRACT_VERSION

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _FakeEntryPoint:
    def __init__(self, name: str, factory: object) -> None:
        self.name = name
        self._factory = factory

    def load(self) -> object:
        return self._factory


def test_registry_resolves_only_registered_and_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ep = _FakeEntryPoint("alpha", _DummyHarness)
    monkeypatch.setattr(
        harnesses_mod,
        "entry_points",
        lambda *, group: [fake_ep] if group == "dopflow.harnesses" else [],
    )
    register_harness("beta", _DummyHarness)
    try:
        assert available_harnesses() == ["alpha", "beta"]

        built_ep = build_harness("alpha", flag=True)
        assert isinstance(built_ep, _DummyHarness)
        assert built_ep.kwargs == {"flag": True}

        built_reg = build_harness("beta", flag=False)
        assert isinstance(built_reg, _DummyHarness)
        assert built_reg.kwargs == {"flag": False}

        # No hard-coded fallback for adapters absent from entry points
        with pytest.raises(KeyError, match=r"unknown harness 'claude'.*available: alpha, beta"):
            build_harness("claude")
    finally:
        unregister_harness("beta")


def test_uninstalled_harness_fails_with_installed_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eps = [
        _FakeEntryPoint("gamma", _DummyHarness),
        _FakeEntryPoint("delta", _DummyHarness),
    ]
    monkeypatch.setattr(
        harnesses_mod,
        "entry_points",
        lambda *, group: eps if group == "dopflow.harnesses" else [],
    )
    with pytest.raises(KeyError) as exc_info:
        build_harness("not-installed")

    msg = str(exc_info.value)
    assert "not-installed" in msg
    assert "(available: delta, gamma)" in msg


def test_harnesses_init_names_no_harness() -> None:
    source = inspect.getsource(harnesses_mod)
    for name in ("claude", "agy"):
        assert name not in source.lower()


@pytest.mark.parametrize("subcommand", ["plan", "run", "resume"])
def test_harness_cli_help_names_no_harness(subcommand: str) -> None:
    result = CliRunner().invoke(app, [subcommand, "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    lines = re.sub(r"\x1b\[[0-9;]*m", "", result.output).splitlines()
    harness_lines = [line for line in lines if "--harness" in line and "--on-harness-switch" not in line]
    assert harness_lines, f"--harness option not found in `dop {subcommand} --help`"
    for line in harness_lines:
        lower = line.lower()
        for name in ("claude", "agy"):
            assert name not in lower, f"`dop {subcommand} --help` mentions {name!r}: {line}"
