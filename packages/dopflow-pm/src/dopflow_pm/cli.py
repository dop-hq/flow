"""CLI for the external PM agent (`dop pm ...` via `dop.commands` and `dop-pm`)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from dopflow_pm.daemon import PmService

app = typer.Typer(
    name="pm",
    help="External PM agent above dopflow waves (ADR-0009).",
    no_args_is_help=True,
)


def _fail(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code=1)


def _build_service(policy: Path | None, repo: Path | None) -> PmService:
    from dopflow_pm.config import load_pm_config
    from dopflow_pm.daemon import PmService
    root = (repo or Path.cwd()).resolve()
    cfg = load_pm_config(policy_path=policy, repo=root)
    return PmService(cfg, repo=root, notify_fn=typer.echo)


@app.command("setup")
def cmd_setup(
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml to update")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview changes without writing files")] = False,
) -> None:
    """Interactive step-by-step setup wizard for `dopflow-pm` and Slack Socket Mode."""
    from dopflow_pm.policy_edit import PolicyEditError
    from dopflow_pm.setup_wizard import run_setup_wizard
    root = (repo or Path.cwd()).resolve()
    try:
        run_setup_wizard(repo=root, policy_path=policy, dry_run=dry_run)
    except PolicyEditError as exc:
        raise _fail(f"dop pm setup: cannot read the policy file: {exc}") from exc


@app.command("init")
def cmd_init(
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
) -> None:
    """Initialize local `~/.dopflow-pm/<project>/PM_STATE.md` and `log/` outside Git branches."""
    svc = _build_service(policy, repo)
    path = svc.memory.ensure_initialized()
    typer.echo(f"Initialized PM state: {path}")


@app.command("status")
def cmd_status(
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print status as JSON")] = False,
) -> None:
    """Show PM memory paths, authority stage, roadmap milestone, and pending proposals."""
    svc = _build_service(policy, repo)
    roadmap = svc.memory.read_roadmap()
    proposals = svc.gate.list_proposals()
    data = {
        "stage": svc.config.stage,
        "state_path": str(svc.memory.state_path),
        "log_path": str(svc.memory.log_path()),
        "roadmap_path": str(svc.memory.roadmap_path),
        "decisions_path": str(svc.memory.decisions_path),
        "active_milestone": roadmap.active_milestone,
        "state_lines": svc.memory.state_line_count(),
        "needs_distillation": svc.memory.needs_distillation(svc.config.state_max_lines),
        "pending_proposals": [
            {"proposal_id": p.proposal_id, "command": p.command_text, "label": p.label}
            for p in proposals
        ],
    }
    if as_json:
        typer.echo(json.dumps(data, indent=2, ensure_ascii=False))
        return
    typer.echo(f"Stage: {data['stage']} | Milestone: {data['active_milestone'] or 'unset'}")
    typer.echo(f"PM_STATE: {data['state_path']} ({data['state_lines']} lines)")
    typer.echo(f"Pending proposals: {len(proposals)}")
    for prop in proposals:
        typer.echo(f"  - [{prop.proposal_id}] {prop.command_text}")


@app.command("heartbeat")
def cmd_heartbeat(
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
) -> None:
    """Run one deterministic stalled-run heartbeat check."""
    from dopflow_pm.daemon import DeliveryError
    from dopflow_pm.runs import DopStatusError
    svc = _build_service(policy, repo)
    try:
        svc.run_heartbeat()
    except (DopStatusError, DeliveryError) as exc:
        raise _fail(f"Heartbeat failed: {exc}") from exc


@app.command("brief")
def cmd_brief(
    run_id: Annotated[str, typer.Argument(help="Run ID to inspect from Class A evidence")],
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
) -> None:
    """Generate a Class A escalation briefing and record Go-gated proposals for a run."""
    svc = _build_service(policy, repo)
    try:
        text, _ = svc.brief_run(run_id)
    except LookupError as exc:
        raise _fail(str(exc)) from exc
    typer.echo(text)


@app.command("prompt")
def cmd_prompt(
    message: Annotated[str, typer.Argument(help="Operator message or trigger text")],
    channel: Annotated[str, typer.Option("--channel", help="Frontend channel label")] = "terminal",
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
) -> None:
    """Print the seeded session prompt (manual + shared PM_STATE.md + trigger) for terminal harnesses."""
    svc = _build_service(policy, repo)
    svc.memory.ensure_initialized()
    typer.echo(
        svc.memory.render_session_prompt(
            manual_path=svc.manual_path,
            trigger_summary=message,
            channel=channel,
        )
    )


@app.command("session")
def cmd_session(
    message: Annotated[str, typer.Argument(help="Operator message to send to the PM agent")],
    harness: Annotated[str | None, typer.Option("--harness", help="Terminal harness: claude or agy")] = None,
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
) -> None:
    """Run one short-lived PM session on a local terminal harness (`claude` or `agy`) over shared memory."""
    svc = _build_service(policy, repo)
    chosen = harness or svc.config.runner.harness
    try:
        reply = svc.handle_operator_message(message, channel=f"terminal:{chosen}", harness=chosen)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        raise _fail(f"Session failed: {exc}") from exc
    typer.echo(reply)


@app.command("approve")
def cmd_approve(
    proposal_id: Annotated[str, typer.Argument(help="Proposal ID to execute after explicit Go")],
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
) -> None:
    """Execute a recorded proposal with explicit operator `Go` (requires Stage 2+)."""
    from dopflow_pm.evidence import ApprovalRequiredError, UnknownProposalError
    svc = _build_service(policy, repo)
    try:
        proc = svc.gate.approve_proposal(proposal_id, operator_reply=f"Go {proposal_id}", stage=svc.config.stage)
    except UnknownProposalError as exc:
        raise _fail(f"No pending proposal `{proposal_id}`; nothing was executed.") from exc
    except ApprovalRequiredError as exc:
        raise _fail(f"Not executed: {exc}") from exc
    svc.memory.append_log(channel="terminal", topic=f"go:{proposal_id}", outcome=f"rc={proc.returncode}")
    if proc.stdout:
        typer.echo(proc.stdout.rstrip())
    if proc.stderr:
        typer.echo(proc.stderr.rstrip(), err=True)
    if proc.returncode != 0:
        typer.echo(f"Failed `{proposal_id}` (exit={proc.returncode}).", err=True)
    raise typer.Exit(code=proc.returncode)


@app.command("daemon")
def cmd_daemon(
    policy: Annotated[Path | None, typer.Option("--policy", help="Path to policy.yaml")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Project repository root")] = None,
) -> None:
    """Run the local PM daemon (Unix socket listener, heartbeat loop, and optional Slack Socket Mode)."""
    import asyncio

    from dopflow_pm.daemon import DaemonError, PmDaemon
    svc = _build_service(policy, repo)
    daemon = PmDaemon(svc)
    try:
        asyncio.run(daemon.run())
    except (DaemonError, ValueError) as exc:
        raise _fail(f"dopflow-pm daemon: {exc}") from exc
