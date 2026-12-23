"""Tests for shared ~/.config/dop/policy.yaml lookup, DOP_EXEC_META_FILE cost reporting, and dop.commands mounting."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import pytest
import typer
import yaml
from typer.testing import CliRunner

import dopflow.cli as cli_mod
from dopflow.engine import StepEngine
from dopflow.journal import EventJournal, NodeCompletedEvent, NodeFailedEvent
from dopflow.report import build_report
from dopflow.schema import load_policy, load_workflow


def _minimal_policy(*, with_burst: bool = False) -> dict[str, object]:
    data: dict[str, object] = {
        "version": 1,
        "accounts": {"acct": {"harness": "claude"}},
    }
    if with_burst:
        data["burst"] = {
            "under_minutes": 3.0,
            "local_workers": 5,
            "default_route": "default",
            "targets": {"gcp-ultra": {"backend": "gcp", "cpus": 4, "memory_gib": 8}},
            "routes": {"default": {"mode": "when-busy", "prefer": ["gcp-ultra"]}},
        }
    return data


def test_policy_lookup_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = tmp_path / "explicit.yaml"
    env_file = tmp_path / "env.yaml"
    dop_file = tmp_path / "dop-policy.yaml"
    legacy_file = tmp_path / "legacy-policy.yaml"
    for p in (explicit, env_file, dop_file, legacy_file):
        p.write_text(yaml.safe_dump(_minimal_policy()), encoding="utf-8")

    monkeypatch.setattr(cli_mod, "DEFAULT_POLICY_PATH", dop_file)
    monkeypatch.setattr(cli_mod, "LEGACY_POLICY_PATH", legacy_file)
    monkeypatch.setenv("DOP_POLICY", str(env_file))

    assert cli_mod._policy_path(explicit) == explicit
    assert cli_mod._policy_path(None) == env_file

    monkeypatch.delenv("DOP_POLICY", raising=False)
    assert cli_mod._policy_path(None) == dop_file

    dop_file.unlink()
    assert cli_mod._policy_path(None) == legacy_file

    legacy_file.unlink()
    assert cli_mod._policy_path(None) is None


def test_policy_spec_accepts_burst_section(tmp_path: Path) -> None:
    pol_path = tmp_path / "policy.yaml"
    pol_path.write_text(yaml.safe_dump(_minimal_policy(with_burst=True)), encoding="utf-8")
    spec = load_policy(pol_path)
    assert "acct" in spec.accounts
    assert spec.burst is not None
    assert spec.burst["local_workers"] == 5


def test_exec_node_records_cost_from_dop_exec_meta_file_and_reports_it(tmp_path: Path) -> None:
    wf_path = tmp_path / "workflow.yaml"
    write_meta = (
        f"{sys.executable} -c "
        "'import json, os; open(os.environ[\"DOP_EXEC_META_FILE\"], \"w\").write("
        "json.dumps({\"cost_usd\": 0.0175, \"backend\": \"gcp\", \"target\": \"gcp-ultra\"}))'"
    )
    wf_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "exec-cost",
                "entry": "build",
                "modules": {
                    "local-step": {"type": "exec", "cmd": "true"},
                    "burst-gate": {"type": "exec", "cmd": write_meta},
                },
                "flows": {"build": [{"use": "local-step"}, {"use": "burst-gate"}]},
            }
        ),
        encoding="utf-8",
    )
    wf = load_workflow(wf_path)
    runs_dir = tmp_path / "runs"
    engine = StepEngine(wf, runs_dir=runs_dir, workflow_dir=tmp_path)
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok

    journal = EventJournal(runs_dir / outcome.run_id)
    events = journal.read_events()
    completed = [e for e in events if isinstance(e, NodeCompletedEvent)]
    by_node = {e.node_id: e for e in completed}
    assert by_node["build/local-step"].cost_usd is None
    assert by_node["build/burst-gate"].cost_usd == pytest.approx(0.0175)

    state = journal.reconstruct()
    assert state.total_cost_usd == pytest.approx(0.0175)

    report = build_report(journal)
    assert report["cost_usd"] == pytest.approx(0.0175)
    assert report["cost_unknown_nodes"] == 0
    task_cost = report["tasks"][0]["cost_usd"]
    assert task_cost["nodes"] == {"build/burst-gate": pytest.approx(0.0175)}
    assert task_cost["total"] == pytest.approx(0.0175)
    assert task_cost["unknown"] == []


def test_failed_exec_node_records_cost_from_dop_exec_meta_file(tmp_path: Path) -> None:
    wf_path = tmp_path / "workflow.yaml"
    write_and_fail = (
        f"{sys.executable} -c "
        "'import json, os, sys; open(os.environ[\"DOP_EXEC_META_FILE\"], \"w\").write("
        "json.dumps({\"cost_usd\": 0.025})); sys.exit(1)'"
    )
    wf_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "exec-cost-fail",
                "entry": "build",
                "modules": {"burst-gate": {"type": "exec", "cmd": write_and_fail}},
                "flows": {"build": [{"use": "burst-gate"}]},
            }
        ),
        encoding="utf-8",
    )
    wf = load_workflow(wf_path)
    runs_dir = tmp_path / "runs"
    engine = StepEngine(wf, runs_dir=runs_dir, workflow_dir=tmp_path)
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert not outcome.ok

    journal = EventJournal(runs_dir / outcome.run_id)
    failed = [e for e in journal.read_events() if isinstance(e, NodeFailedEvent)]
    assert len(failed) == 1
    assert failed[0].cost_usd == pytest.approx(0.025)
    report = build_report(journal)
    assert report["cost_usd"] == pytest.approx(0.025)


def test_mount_plugin_commands_mounts_single_command_typer_without_nesting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_app = typer.Typer(name="burst", help="Burst runner")

    @plugin_app.command(context_settings={"allow_interspersed_args": False})
    def burst(
        cmd: Annotated[list[str] | None, typer.Argument()] = None,
        dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    ) -> None:
        typer.echo(json.dumps({"dry_run": dry_run, "cmd": cmd or []}))

    root = typer.Typer(name="dop")

    @root.command("status")
    def builtin_status() -> None:
        typer.echo("builtin-status")

    fake_eps = [
        SimpleNamespace(name="burst", load=lambda: plugin_app),
        SimpleNamespace(name="exec", load=lambda: plugin_app),
        SimpleNamespace(name="status", load=lambda: plugin_app),  # must not shadow built-in
    ]
    monkeypatch.setattr(cli_mod, "entry_points", lambda *, group: fake_eps if group == "dop.commands" else [])

    cli_mod._mount_plugin_commands(root)
    runner = CliRunner()

    res_burst = runner.invoke(root, ["burst", "--dry-run", "--", "pytest", "-q", "-k", "foo"])
    assert res_burst.exit_code == 0, res_burst.output
    assert json.loads(res_burst.output) == {"dry_run": True, "cmd": ["pytest", "-q", "-k", "foo"]}

    res_exec = runner.invoke(root, ["exec", "--dry-run", "--", "pytest", "-q"])
    assert res_exec.exit_code == 0, res_exec.output
    assert json.loads(res_exec.output) == {"dry_run": True, "cmd": ["pytest", "-q"]}

    res_status = runner.invoke(root, ["status"])
    assert res_status.exit_code == 0
    assert res_status.output.strip() == "builtin-status"


def test_mount_plugin_commands_single_command_without_help(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bare_app = typer.Typer(name="bare")

    @bare_app.command()
    def bare() -> None:
        typer.echo("bare-ran")

    doc_app = typer.Typer(name="doccmd")

    @doc_app.command()
    def doccmd() -> None:
        """Helpful plugin docstring."""
        typer.echo("doccmd-ran")

    root = typer.Typer(name="dop")

    @root.command("status")
    def builtin_status() -> None:
        typer.echo("builtin-status")

    fake_eps = [
        SimpleNamespace(name="bare", load=lambda: bare_app),
        SimpleNamespace(name="doccmd", load=lambda: doc_app),
    ]
    monkeypatch.setattr(cli_mod, "entry_points", lambda *, group: fake_eps if group == "dop.commands" else [])

    cli_mod._mount_plugin_commands(root)
    runner = CliRunner()

    res_help = runner.invoke(root, ["--help"])
    assert res_help.exit_code == 0, res_help.exception or res_help.output
    assert "bare" in res_help.output
    assert "doccmd" in res_help.output
    assert "Helpful plugin docstring." in res_help.output

    res_status = runner.invoke(root, ["status"])
    assert res_status.exit_code == 0, res_status.exception or res_status.output
    assert res_status.output.strip() == "builtin-status"

    res_bare = runner.invoke(root, ["bare"])
    assert res_bare.exit_code == 0, res_bare.exception or res_bare.output
    assert res_bare.output.strip() == "bare-ran"

    res_doc = runner.invoke(root, ["doccmd"])
    assert res_doc.exit_code == 0, res_doc.exception or res_doc.output
    assert res_doc.output.strip() == "doccmd-ran"

    res_doc_help = runner.invoke(root, ["doccmd", "--help"])
    assert res_doc_help.exit_code == 0, res_doc_help.exception or res_doc_help.output
    assert "Helpful plugin docstring." in res_doc_help.output


def test_gen_reference_excludes_external_dop_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "gen_reference.py"
    spec = importlib.util.spec_from_file_location("gen_reference", script_path)
    assert spec is not None and spec.loader is not None
    gen_ref = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen_ref)

    fake_ep = SimpleNamespace(name="burst")
    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda *, group: [fake_ep] if group == cli_mod.DOP_COMMANDS_GROUP else [],
    )
    rendered = gen_ref.render_cli()
    assert "## `dop burst`" not in rendered
    assert "## `dop status`" in rendered
