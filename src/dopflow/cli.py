"""CLI entrypoint for dopflow (`dop`)."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine, Iterator, Sequence
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

import typer
from rich import box
from rich.cells import cell_len, set_cell_size
from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from dopflow import __version__, completion
from dopflow.choices import (
    DEFAULT_LAST,
    FINDINGS_ENV,
    STATUS_FILTERS,
    HarnessSwitchMode,
    Outcome,
    PoolIntake,
    PoolOrder,
    TriageStatus,
)
from dopflow.diff_command import diff_command
from dopflow.plain_console import PlainTextConsole

if TYPE_CHECKING:
    from pydantic import ValidationError

    from dopflow.board import BoardRequest, BoardResponse
    from dopflow.engine import ResumePlanItem, WaveOutcome
    from dopflow.feedback import FeedbackFile, SessionStatsRef
    from dopflow.journal import EventJournal, JournalEvent, PoolPass
    from dopflow.projects import ResolvedProject
    from dopflow.protocols import Notifier, SandboxProvider, Task, TaskProvider, WorkspaceProvider
    from dopflow.routing import PolicyRouter
    from dopflow.rules import IntakeFilter, Rules
    from dopflow.scheduler import SchedulerOutcome
    from dopflow.schema import PolicySpec, RouteOverride, WorkflowSpec
    from dopflow.session_view import SessionStart

completion.register_scripts()
app = typer.Typer(
    name="dop",
    cls=completion.CompletionGroup,
    help="dopflow — workflow orchestrator for the Deterministic Orchestration Platform (dop).",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
wave_app = typer.Typer(
    name="wave",
    help="Change the units and start order of a running wave's pool.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(wave_app, name="wave")
board_app = typer.Typer(
    name="board",
    help="Search, show and write the task board through the running dopflow engine (needs DOP_SOCKET).",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(board_app, name="board")
session_app = typer.Typer(
    name="session",
    help="Read the agent sessions of past and running runs: their prompts and logs.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(session_app, name="session")
findings_app = typer.Typer(
    name="findings",
    help="Collect, list, view, and triage residual review findings from run journals.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(findings_app, name="findings")
console = PlainTextConsole()
err_console = PlainTextConsole(stderr=True)

DOP_POLICY_ENV = "DOP_POLICY"
DOP_COMMANDS_GROUP = "dop.commands"
DEFAULT_POLICY_PATH = Path.home() / ".config" / "dop" / "policy.yaml"
LEGACY_POLICY_PATH = Path.home() / ".config" / "dopflow" / "policy.yaml"
RUNS_DIR_HELP = (
    "Directory containing run event journals (default: the project's runs directory in projects.toml, "
    "else paths.runs of the policy, {repo}/.dopflow/runs unless it sets another)"
)
ProjectOption = Annotated[
    str | None,
    typer.Option("--project", help="Project name from ~/.config/dop/projects.toml (wins over current folder)"),
]
_cli_project: contextvars.ContextVar[str | None] = contextvars.ContextVar("dop_cli_project", default=None)


@app.callback()
def _root_options(project: ProjectOption = None) -> None:
    """Common options for every dop command."""
    _cli_project.set(project)


def _effective_project(project: str | None = None) -> str | None:
    return project if project is not None else _cli_project.get()


def _resolve_cli_project(repo: Path | None = None, project: str | None = None) -> ResolvedProject | None:
    from dopflow.projects import ProjectsError, resolve_project

    try:
        return resolve_project(repo if repo is not None else Path.cwd(), project_name=_effective_project(project))
    except ProjectsError as exc:
        err_console.print(f"[red]project invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc


def _resolve_workflow_and_repo(
    workflow: Path | None,
    repo: Path | None,
    project: str | None,
    *,
    require_project_without_workflow: bool,
) -> tuple[Path, Path, ResolvedProject | None]:
    """Resolve `(workflow, repo, resolved_project)` for `dop run`, `dop plan`, and `dop resume`."""
    explicit_project = _effective_project(project)
    lookup_dir = repo if repo is not None else Path.cwd()
    resolved = _resolve_cli_project(lookup_dir, explicit_project)

    if resolved is not None:
        if repo is None and explicit_project is not None:
            effective_repo = resolved.repo.path if resolved.repo is not None else resolved.project.folder
        else:
            effective_repo = lookup_dir
        if workflow is not None:
            return workflow, effective_repo, resolved
        if resolved.repo is not None and resolved.repo.workflow is not None:
            return resolved.repo.workflow, effective_repo, resolved
        with_workflows = [r.name for r in resolved.project.repos if r.workflow is not None]
        if resolved.repo is not None:
            where = f"repo '{resolved.repo.name}' in project '{resolved.name}'"
        else:
            where = f"project '{resolved.name}'"
        hint = (
            f"pass a workflow path, or run from one of: {', '.join(with_workflows)}"
            if with_workflows
            else "add `workflow = \"...\"` to projects.toml or pass a workflow path"
        )
        err_console.print(f"[red]no workflow configured:[/red] {escape(where)} has no workflow ({escape(hint)})", soft_wrap=True)
        raise typer.Exit(code=1)

    effective_repo = lookup_dir
    if workflow is not None:
        return workflow, effective_repo, None
    from dopflow.projects import projects_path

    has_projects_file = projects_path().is_file()
    if (not require_project_without_workflow or not has_projects_file) and Path("workflow.yaml").is_file():
        return Path("workflow.yaml"), effective_repo, None
    err_console.print(
        "[red]outside every listed project:[/red] no project matches this folder, so nothing starts. "
        "Add this repository to ~/.config/dop/projects.toml, pass --project <name>, "
        "or pass an explicit workflow path (e.g. `dop run path/to/workflow.yaml`).",
        soft_wrap=True,
    )
    raise typer.Exit(code=1)


def _policy_path(policy: Path | None) -> Path | None:
    """The policy.yaml in effect: `--policy`, else `$DOP_POLICY`, else `~/.config/dop/policy.yaml`,
    falling back to `~/.config/dopflow/policy.yaml` when present."""
    if policy is not None:
        return policy
    env_path = os.environ.get(DOP_POLICY_ENV)
    if env_path:
        return Path(env_path).expanduser()
    if DEFAULT_POLICY_PATH.is_file():
        return DEFAULT_POLICY_PATH
    if LEGACY_POLICY_PATH.is_file():
        return LEGACY_POLICY_PATH
    return None


def _default_runs_dir(
    runs_dir: Path | None,
    *,
    repo: Path | None = None,
    policy: Path | None = None,
    project: str | None = None,
) -> Path:
    """`--runs-dir` when given, else the runs directory from `projects.toml` (via `--project` or `repo`),
    else `paths.runs` of the policy in effect. Exits 1 when projects.toml or policy cannot be read."""
    import yaml

    from dopflow.paths import resolve_runs_dir
    from dopflow.projects import ProjectsError

    if runs_dir is not None:
        return runs_dir
    try:
        return resolve_runs_dir(
            repo if repo is not None else Path.cwd(),
            _policy_path(policy),
            project=_effective_project(project),
        )
    except ProjectsError as exc:
        err_console.print(f"[red]project invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc


def _feedback_path(
    flag: Path | None,
    *,
    repo: Path | None = None,
    policy: Path | None = None,
    project: str | None = None,
) -> Path:
    """`--feedback` or `$DOP_FEEDBACK` when given, else the project's feedback file or `paths.feedback`.
    Exits 1 when projects.toml or policy cannot be read."""
    import yaml

    from dopflow.feedback import feedback_path
    from dopflow.projects import ProjectsError

    try:
        return feedback_path(
            flag, repo=repo, policy_path=_policy_path(policy), project=_effective_project(project)
        )
    except ProjectsError as exc:
        err_console.print(f"[red]project invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc


def _findings_path(
    flag: Path | None,
    *,
    repo: Path | None = None,
    policy: Path | None = None,
    project: str | None = None,
) -> Path:
    """Explicit path or `$DOP_FINDINGS` when given, else the project's findings file or `paths.findings`.
    Exits 1 when projects.toml or policy cannot be read."""
    import yaml

    from dopflow.findings_store import findings_path
    from dopflow.projects import ProjectsError

    try:
        return findings_path(
            flag, repo=repo, policy_path=_policy_path(policy), project=_effective_project(project)
        )
    except ProjectsError as exc:
        err_console.print(f"[red]project invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc


def _workspace_provider(repo: Path, policy: Path | None) -> WorkspaceProvider:
    """The workspace provider for `repo`, its lanes in the project's lanes directory or `paths.worktrees`."""
    from dopflow.paths import resolve_worktrees_dir
    from dopflow.plugins import build_workspace_provider
    worktrees = resolve_worktrees_dir(repo, _policy_path(policy), project=_effective_project())
    return build_workspace_provider(repo.resolve(), worktrees_root=worktrees)


def _load_optional_policy(policy: Path | None) -> PolicySpec | None:
    from dopflow.schema import load_policy
    path = _policy_path(policy)
    if path is None:
        return None
    return load_policy(path)


def _warn_deprecated_policy(pol: PolicySpec | None) -> None:
    """Warns about each deprecated term the policy uses; `dop run` journals them instead."""
    for old, new, where in pol.deprecated_terms if pol is not None else []:
        err_console.print(
            f"[yellow]warning:[/yellow] {escape(old)} is deprecated, use {escape(new)} ({escape(where)})",
            soft_wrap=True,
        )


def _load_policy_sandbox(pol: PolicySpec | None) -> SandboxProvider | None:
    """The sandbox provider policy.yaml selects under `enforcement.sandbox`; None for `none`."""
    from dopflow.sandboxes import NO_SANDBOX, load_sandbox
    return load_sandbox(pol.enforcement.sandbox if pol is not None else NO_SANDBOX)


def _load_policy_notifiers(pol: PolicySpec | None) -> list[Notifier]:
    """The notifiers policy.yaml names under `notifiers`, in order."""
    from dopflow.notifiers import load_notifiers
    return load_notifiers(pol.notifiers if pol is not None else [])


def _load_run_harnesses(pol: PolicySpec | None, harness: str | None) -> None:
    """Load the installed harnesses a run can route to (the policy accounts' harnesses and
    `--harness`, else the only installed one), so a harness built against an incompatible
    contract version stops the run before its first node."""
    from dopflow.harnesses import available_harnesses, load_harness, resolve_harness
    names = {account.harness for account in pol.accounts.values()} if pol is not None else set()
    if harness:
        names.add(harness)
    elif pol is None or not pol.accounts:
        try:
            names.add(resolve_harness(None))
        except ValueError:
            return  # the engine names the missing or ambiguous harness itself
    for name in sorted(names & set(available_harnesses())):
        load_harness(name)


def _load_start_harnesses(pol: PolicySpec | None, harness: str | None) -> None:
    """`_load_run_harnesses` for a start, which refuses a `--harness` that is not installed."""
    from dopflow.harnesses import load_harness
    if harness:
        load_harness(harness)  # raises for a name that is not installed
    _load_run_harnesses(pol, harness)


def _route_override(
    pol: PolicySpec | None,
    prefer: str | None,
    routes: list[str] | None,
    allow_harnesses: list[str] | None = None,
    stop_at: list[str] | None = None,
    on_busy: str | None = None,
) -> RouteOverride | None:
    """The override `--prefer`, `--route`, `--allow-harness`, `--stop-at` and `--on-busy` give for this run,
    checked against the policy; None without any of them. Raises ValueError for a value the policy
    does not allow, or when there is no policy to override."""
    from dopflow.schema import RouteOverride
    if prefer is None and not routes and not allow_harnesses and not stop_at and on_busy is None:
        return None
    if pol is None:
        raise ValueError(
            "--prefer, --route, --allow-harness, --stop-at and --on-busy override policy.yaml, "
            "and no policy is in effect (--policy)"
        )
    return RouteOverride.parse(
        pol, prefer=prefer, routes=routes, allow_harnesses=allow_harnesses, stop_at=stop_at, on_busy=on_busy
    )


def _warn_unused_routes(wf: WorkflowSpec, pol: PolicySpec | None, override: RouteOverride | None) -> None:
    """Print a warning for each `--route` key no node of the workflow asks for."""
    from dopflow.validation import unused_route_keys
    if pol is None or override is None:
        return
    for key in unused_route_keys(wf, pol, override):
        err_console.print(
            f"[yellow]warning:[/yellow] --route {escape(key)}: no node of the workflow asks for this route",
            highlight=False,
            soft_wrap=True,
        )


def _policy_router(pol: PolicySpec | None, override: RouteOverride | None) -> PolicyRouter | None:
    """The router of the policy's accounts; None without a policy or for one that sets no accounts
    (it sets only paths, enforcement or the like), which routes as no policy does."""
    from dopflow.routing import PolicyRouter
    return PolicyRouter(pol, route_override=override) if pol is not None and pol.accounts else None


def _fmt_pct(util: float | None) -> str:
    return "—" if util is None else f"{round(util * 100)}%"


def _fmt_wait(seconds: int) -> str:
    hours, rest = divmod(seconds, 3600)
    minutes = -(-rest // 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def _print_resume_plan(items: list[ResumePlanItem], target_console: Console) -> None:
    if not items:
        return
    table = Table(title="Resume Plan")
    table.add_column("Task")
    table.add_column("Node")
    table.add_column("Old Harness")
    table.add_column("Action")
    table.add_column("Details")
    for item in items:
        table.add_row(
            escape(item.task_id or "—"),
            escape(item.node_id),
            escape(item.old_harness or "—"),
            escape(item.action),
            escape(item.reason),
        )
    target_console.print(table)


@app.command()
def version() -> None:
    """Print the installed dopflow version."""
    console.print(f"dopflow {__version__}")


@app.command()
def output(
    key: Annotated[str, typer.Argument(help="Declared output key, e.g. review.findings")],
    value: Annotated[str, typer.Argument(help="JSON value, or - to read it from stdin")],
    text: Annotated[
        bool, typer.Option("--text", help="Take the value as plain text and deliver it as a JSON string")
    ] = False,
) -> None:
    """Deliver one declared output of the running session (needs DOP_OUTPUT_DIR)."""
    from dopflow.outputs import OUTPUT_DIR_ENV, OutputError, deliver
    directory = os.environ.get(OUTPUT_DIR_ENV)
    if not directory:
        err_console.print(f"{OUTPUT_DIR_ENV} is not set: dop output only works inside a dopflow session")
        raise typer.Exit(code=1)
    raw = sys.stdin.read() if value == "-" else value
    if text:
        # A here-document ends in a newline that is not part of the text.
        raw = json.dumps(raw.rstrip("\n") if value == "-" else raw)
    try:
        deliver(Path(directory), key, raw)
    except OutputError as exc:
        err_console.print(str(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc


def _require_board_socket() -> str:
    from dopflow.board import SOCKET_ENV
    sock = os.environ.get(SOCKET_ENV)
    if not sock:
        err_console.print(
            f"{SOCKET_ENV} is not set: dop board only works inside a dopflow session with a running engine"
        )
        raise typer.Exit(code=1)
    return sock


def _send_board(sock: str, req: BoardRequest) -> BoardResponse:
    from dopflow.board import BoardError, send_board_request
    try:
        reply = send_board_request(sock, req)
    except BoardError as exc:
        err_console.print(str(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    if not reply.ok:
        err_console.print(reply.error or "board request failed", markup=False, soft_wrap=True)
        raise typer.Exit(code=1)
    return reply


def _validation_message(exc: ValidationError) -> str:
    first = exc.errors()[0]
    loc = ".".join(str(part) for part in first["loc"])
    msg = first["msg"]
    return f"{loc}: {msg}" if loc else msg


@board_app.command("create")
def board_create(
    title: Annotated[str | None, typer.Option("--title", "-t", help="Task title")] = None,
    description: Annotated[str, typer.Option("--description", "-d", help="Task description")] = "",
    status: Annotated[str, typer.Option("--status", "-s", help="Initial status: todo or ready")] = "todo",
    labels: Annotated[list[str] | None, typer.Option("--label", "-l", help="Label (repeatable)")] = None,
    criteria: Annotated[
        list[str] | None, typer.Option("--ac", "--criterion", help="Acceptance criterion (repeatable)")
    ] = None,
    dependencies: Annotated[
        list[str] | None, typer.Option("--depends-on", "--dep", help="Dependency task ID (repeatable)")
    ] = None,
    parent_id: Annotated[str | None, typer.Option("--parent", "-p", help="Parent task ID")] = None,
    kind: Annotated[str, typer.Option("--kind", help="Task kind")] = "task",
    tier: Annotated[str | None, typer.Option("--tier", help="Routing tier")] = None,
    spec_json: Annotated[
        str | None, typer.Option("--spec", help="TaskSpec JSON object, or - to read from stdin")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the full result as JSON")] = False,
) -> None:
    """Create a task on the board through the running engine and print its real ID."""
    from pydantic import ValidationError

    from dopflow.board import CreateRequest
    from dopflow.protocols import TaskSpec
    sock = _require_board_socket()
    field_flags_used = any(
        [
            title is not None,
            bool(description),
            status != "todo",
            bool(labels),
            bool(criteria),
            bool(dependencies),
            parent_id is not None,
            kind != "task",
            tier is not None,
        ]
    )
    if spec_json is not None and field_flags_used:
        err_console.print("pass either --spec or individual fields (--title, --description, ...), not both")
        raise typer.Exit(code=1)
    if spec_json is not None:
        raw = sys.stdin.read() if spec_json == "-" else spec_json
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            err_console.print(f"--spec is not valid JSON: {exc}", markup=False, soft_wrap=True)
            raise typer.Exit(code=1) from exc
        if not isinstance(data, dict):
            err_console.print("--spec must be a JSON object", markup=False)
            raise typer.Exit(code=1)
        payload = data
    else:
        if title is None:
            err_console.print("create requires --title (or --spec with JSON)")
            raise typer.Exit(code=1)
        payload = {
            "title": title,
            "description": description,
            "status": status,
            "labels": list(labels or []),
            "criteria": list(criteria or []),
            "dependencies": list(dependencies or []),
            "parent_id": parent_id,
            "kind": kind,
            "tier": tier,
        }
    try:
        req = CreateRequest(spec=TaskSpec.model_validate(payload))
    except ValidationError as exc:
        err_console.print(_validation_message(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    reply = _send_board(sock, req)
    dropped = reply.result.get("labels_dropped") or []
    if dropped and not as_json:
        err_console.print(f"warning: labels dropped by board: {', '.join(dropped)}", markup=False, soft_wrap=True)
    if as_json:
        typer.echo(json.dumps({**reply.result, "replayed": reply.replayed}, ensure_ascii=False))
    else:
        typer.echo(str(reply.result["id"]))


@board_app.command("comment")
def board_comment(
    body: Annotated[str, typer.Argument(help="Comment text, or - to read from stdin")],
    task: Annotated[
        str | None, typer.Option("--task", "-t", help="Target task ID (default: the session's task)")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
) -> None:
    """Post a comment on a task through the running engine."""
    from pydantic import ValidationError

    from dopflow.board import CommentRequest
    sock = _require_board_socket()
    text = sys.stdin.read() if body == "-" else body
    try:
        req = CommentRequest(task_id=task, body=text)
    except ValidationError as exc:
        err_console.print(_validation_message(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    reply = _send_board(sock, req)
    if as_json:
        typer.echo(json.dumps({**reply.result, "replayed": reply.replayed}, ensure_ascii=False))
    else:
        typer.echo(f"commented on {reply.result['task_id']}")


@board_app.command("note")
def board_note(
    body: Annotated[str, typer.Argument(help="Note text to append, or - to read from stdin")],
    task: Annotated[
        str | None, typer.Option("--task", "-t", help="Target task ID (default: the session's task)")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
) -> None:
    """Append a note to a task through the running engine."""
    from pydantic import ValidationError

    from dopflow.board import NoteRequest
    sock = _require_board_socket()
    text = sys.stdin.read() if body == "-" else body
    try:
        req = NoteRequest(task_id=task, body=text)
    except ValidationError as exc:
        err_console.print(_validation_message(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    reply = _send_board(sock, req)
    if as_json:
        typer.echo(json.dumps({**reply.result, "replayed": reply.replayed}, ensure_ascii=False))
    else:
        typer.echo(f"noted on {reply.result['task_id']}")


@board_app.command("label")
def board_label(
    add: Annotated[list[str] | None, typer.Option("--add", "-a", help="Label to add (repeatable)")] = None,
    remove: Annotated[list[str] | None, typer.Option("--remove", "-r", help="Label to remove (repeatable)")] = None,
    task: Annotated[
        str | None, typer.Option("--task", "-t", help="Target task ID (default: the session's task)")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
) -> None:
    """Add or remove labels on a task through the running engine."""
    from pydantic import ValidationError

    from dopflow.board import LabelRequest
    sock = _require_board_socket()
    try:
        req = LabelRequest(task_id=task, add=list(add or []), remove=list(remove or []))
    except ValidationError as exc:
        err_console.print(_validation_message(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    reply = _send_board(sock, req)
    if as_json:
        typer.echo(json.dumps({**reply.result, "replayed": reply.replayed}, ensure_ascii=False))
    else:
        typer.echo(f"updated labels on {reply.result['task_id']}")


@board_app.command("search")
def board_search(
    words: Annotated[list[str], typer.Argument(help="Words a task's ID, title or description all hold")],
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
) -> None:
    """Search the board's tasks through the running engine: ID, status, labels and title, open ones first."""
    from pydantic import ValidationError

    from dopflow.board import SearchRequest
    sock = _require_board_socket()
    try:
        req = SearchRequest(words=words)
    except ValidationError as exc:
        err_console.print(_validation_message(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    result = _send_board(sock, req).result
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    for task in result["tasks"]:
        # the labels stand before the title, so a title cannot pass for them
        labels = f"(labels: {', '.join(task['labels']) if task['labels'] else 'none'})  "
        typer.echo(f"{task['id']}  {task['status']}  {labels}{task['title']}")
    if result["left_out"]:
        typer.echo(f"{result['left_out']} more matching tasks left out")
    if result["active_unread"] is None:
        typer.echo("active tasks could not be read, so some may be missing")
    elif result["active_unread"]:
        typer.echo(f"{result['active_unread']} active tasks could not be read and were not searched")
    if result["done_unread"]:
        typer.echo(f"{result['done_unread']} done tasks could not be read and were not searched")
    if not result["done_searched"]:
        typer.echo("done tasks were not searched")


def _indented(text: str, by: str = "  ") -> str:
    """`text` with `by` in front of every line that is not empty."""
    return "\n".join(by + line if line else line for line in text.split("\n"))


@board_app.command("show")
def board_show(
    task_id: Annotated[str, typer.Argument(metavar="ID", help="Task ID")],
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
) -> None:
    """Show a task's labels, description, criteria, rulings and the notes agent sessions signed,
    through the running engine."""
    from pydantic import ValidationError

    from dopflow.board import ShowRequest
    sock = _require_board_socket()
    try:
        req = ShowRequest(task_id=task_id)
    except ValidationError as exc:
        err_console.print(_validation_message(exc), markup=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    result = _send_board(sock, req).result
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    # only dopflow's own lines start at column 0, so the board's text cannot pass for a section
    typer.echo(f"{result['id']}  {result['status']}  {result['title']}")
    if result["labels"]:
        typer.echo(f"labels: {', '.join(result['labels'])}")
    if result["description"]:
        typer.echo(f"\nDescription:\n{_indented(result['description'])}")
    if result["criteria"]:
        typer.echo("\nCriteria:")
        for item in result["criteria"]:
            first, *rest = item["text"].split("\n")
            typer.echo(f"  #{item['number']} [{'x' if item['checked'] else ' '}] {first}")
            if rest:
                typer.echo(_indented("\n".join(rest), "    "))
    if result["rulings"]:
        typer.echo("\nRulings:")
        typer.echo("\n\n".join(_indented(ruling) for ruling in result["rulings"]))
    if result["session_notes"]:
        typer.echo("\nNotes of agent sessions (not rulings):")
        typer.echo("\n\n".join(_indented(note) for note in result["session_notes"]))


@app.command("schema")
def schema_cmd(
    name: Annotated[str, typer.Argument(help="Format to print the schema of: workflow or policy")],
) -> None:
    """Print the JSON Schema of workflow.yaml or policy.yaml, generated from the models."""
    from dopflow.json_schema import SCHEMA_NAMES, render_schema

    if name not in SCHEMA_NAMES:
        err_console.print(f"[red]unknown schema:[/red] {escape(name)} (expected one of {', '.join(SCHEMA_NAMES)})")
        raise typer.Exit(code=2)
    typer.echo(render_schema(name), nl=False)


@app.command()
def validate(
    workflow: Annotated[
        Path, typer.Argument(help="Path to workflow.yaml")
    ] = Path("workflow.yaml"),
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Optional path to policy.yaml")
    ] = None,
    repo: Annotated[
        Path, typer.Option("--repo", help="Repository whose expectation files are checked")
    ] = Path("."),
) -> None:
    """Statically validate a workflow (and optional policy and the repository's expectation files) before running."""
    import yaml

    from dopflow.expectations import expectations_dir, load_expectations
    from dopflow.paths import read_paths
    from dopflow.schema import load_policy, load_workflow
    from dopflow.validation import arm_flows, validate_policy, validate_workflow
    try:
        wf = load_workflow(workflow)
    except Exception as exc:
        err_console.print(f"[red]workflow invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc

    try:
        paths = read_paths(_policy_path(policy))
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    arms: set[str] = set()
    if policy is not None:
        # a policy that does not load is reported below
        with contextlib.suppress(Exception):
            arms = arm_flows(load_policy(policy))
    report = validate_workflow(wf, workflow.resolve().parent, paths, arm_flows=arms)
    for warning in report.warnings:
        err_console.print(f"[yellow]warning:[/yellow] {escape(warning)}", soft_wrap=True)
    if report.errors:
        for error in report.errors:
            err_console.print(f"[red]workflow invalid:[/red] {escape(error)}", soft_wrap=True)
        raise typer.Exit(code=1)

    console.print(
        f"[green]workflow ok:[/green] {escape(wf.name)} "
        f"({len(wf.modules)} modules, {len(wf.flows)} flows, entry={escape(wf.entry)}, "
        f"land={escape(wf.scheduler.land or 'none')})"
    )

    if policy is not None:
        try:
            pol = load_policy(policy)
        except Exception as exc:
            err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}")
            raise typer.Exit(code=1) from exc
        _warn_deprecated_policy(pol)
        policy_report = validate_policy(wf, pol)
        for warning in policy_report.warnings:
            err_console.print(f"[yellow]warning:[/yellow] {escape(warning)}", soft_wrap=True)
        if policy_report.errors:
            for error in policy_report.errors:
                err_console.print(f"[red]policy invalid:[/red] {escape(error)}", soft_wrap=True)
            raise typer.Exit(code=1)
        console.print(
            f"[green]policy ok:[/green] {len(pol.accounts)} accounts, "
            f"{len(pol.routes)} routes, {len(pol.experiments)} experiments"
        )

    try:
        directory = expectations_dir(repo, _policy_path(policy))
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    if directory.is_dir():
        loaded, problems = load_expectations(directory)
        if problems:
            for problem in problems:
                err_console.print(f"[red]expectation invalid:[/red] {escape(problem.format())}", soft_wrap=True)
            raise typer.Exit(code=1)
        console.print(f"[green]expectations ok:[/green] {len(loaded)} in {escape(str(directory))}")


@app.command("init")
def init_command(
    repo: Annotated[
        Path, typer.Option("--repo", help="Repository root to set dopflow up in")
    ] = Path("."),
    config_dir: Annotated[
        Path, typer.Option("--dir", help="Config directory, relative to the repository root")
    ] = Path(".dopflow"),
    workflow: Annotated[
        Path | None, typer.Option("--workflow", help="Starter workflow path (default: <dir>/workflow.yaml)")
    ] = None,
    prompts: Annotated[
        Path | None, typer.Option("--prompts-dir", help="Starter prompts directory (default: <dir>/prompts)")
    ] = None,
    yard_tui: Annotated[
        Path | None, typer.Option("--yard-tui", help="yard-tui manifest path (default: <dir>/yard-tui.toml)")
    ] = None,
    no_yard_tui: Annotated[bool, typer.Option("--no-yard-tui", help="Do not write a yard-tui manifest")] = False,
    runs_dir: Annotated[
        str | None,
        typer.Option("--runs-dir", help="Runs directory to write to the policy as paths.runs; {repo} names the main checkout, {checkout} the current checkout"),
    ] = None,
    worktrees_dir: Annotated[
        str | None,
        typer.Option("--worktrees-dir", help="Lane directory to write to the policy as paths.worktrees"),
    ] = None,
    feedback_file: Annotated[
        str | None,
        typer.Option("--feedback-file", help="Feedback file to write to the policy as paths.feedback"),
    ] = None,
    findings_file: Annotated[
        str | None,
        typer.Option("--findings-file", help="Residual findings file to write to the policy as paths.findings"),
    ] = None,
    evaluations_dir: Annotated[
        str | None,
        typer.Option("--evaluations-dir", help="Evaluation reports directory to write to the policy as paths.evaluations"),
    ] = None,
    expectations_dir_answer: Annotated[
        str | None,
        typer.Option("--expectations-dir", help="Expectation files directory to write to the policy as paths.expectations"),
    ] = None,
    audit_dir_answer: Annotated[
        str | None,
        typer.Option("--audit-dir", help="Skill audit CSV directory to write to the policy as paths.audit"),
    ] = None,
    audit_checks_dir: Annotated[
        str | None,
        typer.Option("--audit-checks-dir", help="Audit check files directory to write to the policy as paths.audit_checks"),
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Take the defaults for the paths without asking")
    ] = False,
    force: Annotated[bool, typer.Option("--force", help="Overwrite existing scaffold files")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print what would be created or changed and write nothing")
    ] = False,
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="policy.yaml to write the paths to")
    ] = None,
) -> None:
    """Set dopflow up in a repository.

    Writes a starter `workflow.yaml`, its `prompts/` and a yard-tui manifest under `.dopflow/` (`--dir`;
    `--workflow`, `--prompts-dir` and `--yard-tui` place each file elsewhere), adds `.dopflow/runs/` and
    `.dopflow/worktrees/` to `.gitignore`, and writes `paths.runs`, `paths.worktrees`, `paths.feedback`,
    `paths.findings`, `paths.evaluations`, `paths.expectations`, `paths.audit` and `paths.audit_checks` to the policy (`--policy`, else `$DOP_POLICY`, else
    `~/.config/dop/policy.yaml`, created when missing; the rest of the file stays as it is). It asks
    for the paths with their defaults, unless a flag (`--runs-dir`, `--worktrees-dir`, `--feedback-file`,
    `--findings-file`, `--evaluations-dir`, `--expectations-dir`, `--audit-dir`, `--audit-checks-dir`) or `--yes` answers. The values may contain `{repo}` (the repository's main checkout) or `{checkout}` (the root of the checkout `dop` runs in).

    It refuses to overwrite an existing scaffold file and writes nothing then, unless `--force`.
    `--dry-run` prints the plan only. The generated workflow is validated.
    """
    import yaml

    from dopflow.init import (
        gitignore_text,
        ignores_dopflow_whole,
        plan_scaffold,
        policy_text,
        write_text,
    )
    from dopflow.paths import expand, read_paths
    from dopflow.schema import PathsSpec, load_workflow
    from dopflow.validation import validate_workflow
    root = repo.resolve()
    base = root / config_dir
    workflow_path = root / workflow if workflow else base / "workflow.yaml"
    prompts_path = root / prompts if prompts else base / "prompts"
    yard_tui_path = None if no_yard_tui else root / yard_tui if yard_tui else base / "yard-tui.toml"
    policy_file = _policy_path(policy) or DEFAULT_POLICY_PATH

    try:
        current = read_paths(policy_file)
        files = plan_scaffold(root, workflow=workflow_path, prompts=prompts_path, yard_tui=yard_tui_path)
        existing = [f.path for f in files if f.path.exists()]
        if existing and not force:
            names = ", ".join(str(p) for p in existing)
            raise ValueError(f"already exists: {names}; nothing was written (--force overwrites)")
        flags = {
            "runs": runs_dir,
            "worktrees": worktrees_dir,
            "feedback": feedback_file,
            "findings": findings_file,
            "evaluations": evaluations_dir,
            "expectations": expectations_dir_answer,
            "audit": audit_dir_answer,
            "audit_checks": audit_checks_dir,
        }
        questions = {
            "runs": "Runs directory (paths.runs)",
            "worktrees": "Lane directory (paths.worktrees)",
            "feedback": "Feedback file (paths.feedback)",
            "findings": "Residual findings file (paths.findings)",
            "evaluations": "Evaluation reports directory (paths.evaluations)",
            "expectations": "Expectation files directory (paths.expectations)",
            "audit": "Skill audit CSV directory (paths.audit)",
            "audit_checks": "Audit check files directory (paths.audit_checks)",
        }
        answers: dict[str, str] = {}
        for key, flag in flags.items():
            default = getattr(current, key)
            answers[key] = flag if flag is not None else default if yes else typer.prompt(questions[key], default=default)
        for template in answers.values():
            expand(template, root)  # rejects a placeholder other than {repo} and {checkout}
        policy_before = policy_file.read_text(encoding="utf-8") if policy_file.is_file() else None
        policy_after = policy_text(policy_before, answers)
        ignore_file = root / ".gitignore"
        ignore_before = ignore_file.read_text(encoding="utf-8") if ignore_file.is_file() else None
        entries = _ignore_entries({k: answers[k] for k in ("runs", "worktrees")}, root) if (root / ".git").exists() else []
        ignore_after = gitignore_text(ignore_before, entries)
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]init failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc

    verb = "would " if dry_run else ""
    for f in files:
        console.print(f"{verb}{'overwrite' if f.path.exists() else 'create'} {escape(str(f.path))}", soft_wrap=True)
    if policy_after != (policy_before or ""):
        shown = ", ".join(f"paths.{k} = {v}" for k, v in answers.items())
        console.print(
            f"{verb}{'update' if policy_before is not None else 'create'} {escape(str(policy_file))}: {escape(shown)}",
            soft_wrap=True,
        )
    else:
        console.print(f"{escape(str(policy_file))} already sets these paths", soft_wrap=True)
    if ignore_after is not None:
        console.print(
            f"{verb}add {escape(', '.join(entries))} to {escape(str(ignore_file))}",
            soft_wrap=True,
        )
    if ignores_dopflow_whole(ignore_before):
        err_console.print(
            "[yellow]warning:[/yellow] .gitignore ignores .dopflow/ whole, so git ignores the files above; "
            "replace that line by .dopflow/runs/ and .dopflow/worktrees/",
            soft_wrap=True,
        )
    if dry_run:
        return

    for f in files:
        write_text(f.path, f.text)
    if policy_after != (policy_before or ""):
        write_text(policy_file, policy_after)
    if ignore_after is not None:
        write_text(ignore_file, ignore_after)

    wf = load_workflow(workflow_path)
    report = validate_workflow(wf, workflow_path.parent, PathsSpec.model_validate(answers))
    if report.errors:
        for error in report.errors:
            err_console.print(f"[red]workflow invalid:[/red] {escape(error)}", soft_wrap=True)
        raise typer.Exit(code=1)
    console.print(f"[green]workflow ok:[/green] {escape(str(workflow_path))}", soft_wrap=True)


def _ignore_entries(answers: dict[str, str], root: Path) -> list[str]:
    """The `.gitignore` entries for the directories `answers` set inside the checkout at `root`: a
    value under `{repo}/` or `{checkout}/` names a path relative to any checkout of the repository,
    another value counts when it resolves inside `root`."""
    from dopflow.paths import expand, runtime_suffixes
    from dopflow.schema import CHECKOUT_PLACEHOLDER, REPO_PLACEHOLDER, PathsSpec
    inside = runtime_suffixes(PathsSpec.model_validate(answers))
    prefixes = (REPO_PLACEHOLDER + "/", CHECKOUT_PLACEHOLDER + "/")
    for template in answers.values():
        if not template.startswith(prefixes):
            with contextlib.suppress(ValueError):
                inside.add(expand(template, root).resolve().relative_to(root).as_posix())
    return [f"{entry}/" for entry in sorted(inside)]


@app.command("paths")
def paths_command(
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    project: ProjectOption = None,
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml (read for paths)")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the paths as a JSON object")] = False,
) -> None:
    """Print the places resolved for the project or repository: the runs, worktrees,
    feedback file, findings file, evaluations, expectations, audit and audit check directories. A skill reads them here instead of naming them.
    `$DOP_FEEDBACK` and `$DOP_FINDINGS` replace the feedback and findings files. Reads `projects.toml` and policy; writes nothing."""
    import yaml

    from dopflow.paths import resolve_all
    from dopflow.projects import ProjectsError

    effective_project = _effective_project(project)
    try:
        resolved = {k: str(v) for k, v in resolve_all(repo, _policy_path(policy), project=effective_project).items()}
        resolved["feedback"] = str(_feedback_path(None, repo=repo, policy=policy, project=effective_project))
        resolved["findings"] = str(_findings_path(None, repo=repo, policy=policy, project=effective_project))
    except ProjectsError as exc:
        err_console.print(f"[red]project invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(resolved, ensure_ascii=False, indent=2))
        return
    for key, value in resolved.items():
        typer.echo(f"{key}: {value}")


@app.command("projects")
def projects_command(
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="Path to projects.toml (default: $DOP_PROJECTS or ~/.config/dop/projects.toml)"),
    ] = None,
    names: Annotated[
        bool,
        typer.Option("--names", help="Print the project names as a JSON list (for a console's [switch].command)"),
    ] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the resolved projects catalog as JSON")] = False,
    check: Annotated[bool, typer.Option("--check", help="Validate projects.toml, print a summary, and exit")] = False,
) -> None:
    """List or validate the machine's project list (`~/.config/dop/projects.toml`).

    Reads the file and verifies that every named folder and workflow file exists and no project,
    repository or task prefix is named twice; writes nothing."""
    from dopflow.projects import ProjectsError, load_projects

    if names and as_json:
        err_console.print("[red]error:[/red] use either --names or --json, not both", soft_wrap=True)
        raise typer.Exit(code=2)

    try:
        catalog = load_projects(file)
    except ProjectsError as exc:
        err_console.print(escape(str(exc)), soft_wrap=True)
        raise typer.Exit(code=1) from exc

    if names:
        typer.echo(json.dumps(list(catalog.names()), ensure_ascii=False))
        return
    if as_json:
        typer.echo(json.dumps(catalog.to_dict(), ensure_ascii=False, indent=2))
        return
    if check:
        typer.echo(f"{catalog.path}: ok · {len(catalog.projects)} projects ({', '.join(catalog.names())})")
        return
    for project in catalog.projects:
        repos = ", ".join(r.name for r in project.repos)
        boards = ", ".join(b.prefix for b in project.boards) or "-"
        typer.echo(f"{project.name}: repos [{repos}] · boards [{boards}] · runs {len(project.runs_dirs())} · lanes {len(project.lane_dirs())}")


@app.command()
def diagram(
    workflow: Annotated[
        Path, typer.Argument(help="Path to workflow.yaml")
    ] = Path("workflow.yaml"),
    format: Annotated[
        Literal["mermaid", "html"],
        typer.Option("--format", "-f", help="Output format: mermaid or html"),
    ] = "mermaid",
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="Write diagram to file instead of stdout")
    ] = None,
) -> None:
    """Render a workflow.yaml to Mermaid or a self-contained HTML preview."""
    from dopflow.diagram import to_html, to_mermaid
    from dopflow.schema import load_workflow
    try:
        wf = load_workflow(workflow)
    except Exception as exc:
        err_console.print(f"[red]workflow invalid:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc

    rendered = to_html(wf) if format == "html" else to_mermaid(wf)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
        console.print(f"[green]wrote {format} diagram:[/green] {escape(str(out))}")
    else:
        typer.echo(rendered, nl=False)


IntakeOption = Annotated[
    list[str] | None,
    typer.Option(
        "--intake",
        help=(
            "For this run, narrow the workflow's intake to the tasks that meet <field>=<value> or "
            "<field>!=<value>: a task field (status, label, kind, tier, parent) or a key of the "
            "board's task metadata, such as milestone. Clauses separated by commas all apply. Repeatable"
        ),
        autocompletion=completion.intake_filters,
    ),
]


def _intake_option(values: list[str] | None, only: str | None) -> tuple[IntakeFilter, ...]:
    """The clauses of `--intake`; exits when one is malformed or `--only` is given too."""
    if not values:
        return ()
    from dopflow.rules import parse_intake_filters

    if only is not None:
        err_console.print("[red]refused:[/red] --intake and --only exclude each other: --only names one task")
        raise typer.Exit(code=1)
    try:
        return parse_intake_filters(values)
    except ValueError as exc:
        err_console.print(f"[red]refused:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc


def _warn_unknown_intake_keys(filters: Sequence[IntakeFilter], provider: TaskProvider | None) -> None:
    """Name each key of `--intake` that is no task field and that no task on the board carries."""
    if not filters or provider is None:
        return
    from dopflow.rules import unknown_filter_keys

    try:
        board = provider.list_tasks()
    except Exception:  # noqa: BLE001 - the command that follows reports a board it cannot read
        return
    for key in unknown_filter_keys(filters, board):
        err_console.print(
            f"[yellow]warning:[/yellow] --intake: no task on the board carries '{escape(key)}'",
            highlight=False,
            soft_wrap=True,
        )


def _running(board: list[Task]) -> list[Task]:
    """Tasks `dop plan` treats as running: those the board shows `in_progress`."""
    return [t for t in board if t.status == "in_progress"]


@app.command()
def plan(
    workflow: Annotated[
        Path | None, typer.Argument(help="Path to workflow.yaml (default: workflow from projects.toml for this repo)")
    ] = None,
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml")
    ] = None,
    only: Annotated[
        str | None, typer.Option("--only", help="Plan for a single task ID", autocompletion=completion.task_ids)
    ] = None,
    tasks: Annotated[
        Path | None, typer.Option("--tasks", help="Path to tasks.yaml or Backlog.md root")
    ] = None,
    repo: Annotated[
        Path | None, typer.Option("--repo", help="Repository root for workspace inspection")
    ] = None,
    project: ProjectOption = None,
    harness: Annotated[
        str | None, typer.Option("--harness", help="Explicit harness override (name of an installed harness)", autocompletion=completion.harnesses)
    ] = None,
    on_harness_switch: Annotated[
        HarnessSwitchMode | None,
        typer.Option(
            "--on-harness-switch",
            help=(
                "When resuming with another harness, or when an account limit resets beyond "
                "policy.wait_for_reset_up_to_min: park, takeover, restart"
            ),
        ),
    ] = None,
    prefer: Annotated[
        str | None,
        typer.Option(
            "--prefer",
            help=(
                "For this run, every route's preference in place of policy.prefer and the routes' own: "
                "order, least-busy, least-headroom or most-headroom"
            ),
            autocompletion=completion.preferences,
        ),
    ] = None,
    routes: Annotated[
        list[str] | None,
        typer.Option(
            "--route",
            help=(
                "For this run, the accounts of a route, and with :<prefer> its preference, as "
                "<key>=<accounts>[:<prefer>]; accounts separated by commas, key * for every route, "
                "<kind> for every tier of a kind, <kind>:<tier> over <kind>, both over *. Repeatable"
            ),
            autocompletion=completion.routes,
        ),
    ] = None,
    allow_harnesses: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-harness",
            help=(
                "For this run, the routes may take the accounts with opt_in: true on this harness, "
                "where a route lists them. Repeatable"
            ),
            autocompletion=completion.harnesses,
        ),
    ] = None,
    stop_at: Annotated[
        list[str] | None,
        typer.Option(
            "--stop-at",
            help=(
                "For this run, the quota utilisation at which the router stops picking an account, "
                "replacing its stop_at: <account>=<percent> for both windows, or "
                "<account>=<window>:<percent>[,<window>:<percent>] with windows 5h and 7d; "
                "account * for every account, an account's own entry over *. Repeatable"
            ),
            autocompletion=completion.stop_at,
        ),
    ] = None,
    on_busy: Annotated[
        str | None,
        typer.Option(
            "--on-busy",
            help=(
                "For this run, what every route does while a preferred account with quota left has no "
                "free slot, in place of policy.on_busy and the routes' own: wait (for a slot) or "
                "fallback (go on to the later accounts and the route's fallback)"
            ),
            autocompletion=completion.on_busy,
        ),
    ] = None,
    order: Annotated[
        PoolOrder | None,
        typer.Option(
            "--order",
            help=(
                "Start order of a wave run's pools, over the workflow's `order:` for this run: "
                "critical-path (the unit heading the longest dependency chain first) or board"
            ),
        ),
    ] = None,
    concurrency: Annotated[
        int | None,
        typer.Option(
            "--concurrency",
            min=1,
            help=(
                "Units run at once for this run, over scheduler.concurrency (or over each pool's "
                "concurrency in a wave workflow), still capped by the accounts' combined max_concurrent"
            ),
        ),
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    base_ref: Annotated[
        str, typer.Option("--base-ref", help="Git base ref for worktree inspection")
    ] = "HEAD",
    intake: IntakeOption = None,
) -> None:
    """Strictly read-only preview of accounts, quotas, experiment arm, planned nodes and worktree."""
    from dopflow.engine import build_plan
    from dopflow.harnesses import resolve_harness
    from dopflow.journal import read_state, scheduler_alive
    from dopflow.moves import moved_tasks
    from dopflow.plugins import build_task_provider, loaded_adapters
    from dopflow.protocols import CONTRACT_VERSION, Task
    from dopflow.rules import filtered, select_tasks, start_order, waiting_tasks
    from dopflow.sandboxes import NO_SANDBOX
    from dopflow.scheduler import lane_count
    from dopflow.schema import load_workflow
    from dopflow.unit_plan import describe as describe_packages
    filters = _intake_option(intake, only)
    resolved_workflow, effective_repo, resolved_project = _resolve_workflow_and_repo(
        workflow, repo, project, require_project_without_workflow=False
    )
    workflow = resolved_workflow
    repo = effective_repo
    effective_project = _effective_project(project)
    _cli_project.set(effective_project)
    console.print("Preview: a simulated start, nothing runs from this command.", highlight=False, soft_wrap=True)
    if resolved_project is not None:
        console.print(f"[bold]Project:[/bold] {escape(resolved_project.name)}", highlight=False, soft_wrap=True)
    runs_dir = _default_runs_dir(runs_dir, repo=repo, policy=policy, project=effective_project)
    try:
        wf = load_workflow(workflow)
        pol = _load_optional_policy(policy)
        task_provider = build_task_provider(
            wf, workflow_path=workflow, tasks_path=tasks, repo=repo.resolve()
        )
        sandbox_name = pol.enforcement.sandbox if pol is not None else NO_SANDBOX
        sandbox = _load_policy_sandbox(pol)
        withheld = pol.enforcement.withheld_credentials() if pol is not None else None
        read_only = pol.enforcement.read_only if pol is not None else "lane"
        ws_provider = _workspace_provider(repo, policy)
        _load_run_harnesses(pol, harness)
        override = _route_override(pol, prefer, routes, allow_harnesses, stop_at, on_busy)
    except Exception as exc:
        err_console.print(f"[red]plan failed:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    _warn_deprecated_policy(pol)
    _warn_unused_routes(wf, pol, override)

    rules = filtered(wf.rules(), filters)
    _warn_unknown_intake_keys(filters, task_provider)
    router = _policy_router(pol, override)
    lanes, lanes_source = lane_count(wf, router, harness, concurrency=concurrency)
    # a live scheduler's lanes and units decide what starts next, as in its own pick: its running
    # units take lanes and count as running, and it starts no unit it already ran
    attempted: set[str] = set()
    on_lanes: set[str] = set()
    sched = read_state(runs_dir)
    if sched is not None and scheduler_alive(sched):
        lanes = int(sched.get("lanes") or lanes)
        units = sched.get("units") or {}
        attempted = set(units)
        on_lanes = {k for k, u in units.items() if isinstance(u, dict) and u.get("status") == "running"}
        lanes_source = f"the scheduler running on {runs_dir} (pid {sched.get('pid')}), {len(on_lanes)} busy"
    selected: Task | None = None
    skipped: list[tuple[Task, str]] = []
    starting: list[Task] = []
    waiting: list[tuple[Task, str]] = []
    if only is not None:
        if task_provider is not None:
            try:
                selected = task_provider.get_task(only)
            except KeyError as exc:
                err_console.print(f"[red]task not found:[/red] {escape(str(exc))}")
                raise typer.Exit(code=1) from exc
            except Exception as exc:
                err_console.print(f"[red]plan failed:[/red] {escape(str(exc))}")
                raise typer.Exit(code=1) from exc
            reason = rules.intake(selected)
            if reason is not None:
                skipped = [(selected, reason)]
            else:
                board = task_provider.list_tasks()
                _, waiting = waiting_tasks(
                    [selected],
                    board,
                    _running(board),
                    rules,
                    moved=moved_tasks(runs_dir, board),
                    provider=task_provider,
                    would_start=(),
                )
        else:
            selected = Task(id=only, title=only)
    elif task_provider is not None:
        board = task_provider.list_tasks()
        admitted, skipped = select_tasks(board, rules)
        admitted = [t for t in admitted if t.id not in attempted]
        running = [t for t in board if t.status == "in_progress" or t.id in on_lanes]
        starting, waiting = start_order(
            admitted,
            board,
            running,
            rules,
            lanes,
            taken=len(on_lanes),
            moved=moved_tasks(runs_dir, board),
            provider=task_provider,
            preview=True,
        )
        selected = starting[0] if starting else None

    try:
        report = build_plan(
            wf,
            router=router,
            task=selected,
            workspace=ws_provider,
            harness_override=harness,
            on_harness_switch=on_harness_switch,
            runs_dir=runs_dir,
            base_ref=base_ref,
            sandbox=sandbox,
            withheld=withheld,
            read_only=read_only,
            locks=pol.locks if pol is not None else None,
            check_tasks=[*starting, *(task for task, _ in waiting)],
            workflow_dir=workflow.resolve().parent,
            workflow_path=workflow,
            read_task=task_provider.get_task if task_provider is not None else None,
        )
    except Exception as exc:
        err_console.print(f"[red]plan failed:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc

    console.print(f"[bold]Workflow:[/bold] {escape(report.workflow)} (entry={escape(report.entry)})")
    if filters:
        console.print(
            f"[bold]Intake filters (--intake):[/bold] {escape(', '.join(map(str, filters)))}",
            highlight=False,
            soft_wrap=True,
        )
    if wf.is_wave:
        if concurrency is not None:
            pool_n, pool_source = lane_count(wf, router, harness, concurrency=concurrency)
            pools = ", ".join(f"{step.step_id} {pool_n} ({pool_source})" for _, step in wf.wave_pools())
            tail = "" if "capped by" in pool_source else ", capped by the accounts' combined max_concurrent"
            console.print(
                f"[bold]Wave:[/bold] dop run runs one wave run; unit runs at once per pool: {escape(pools)}{escape(tail)}",
                highlight=False,
            )
        else:
            pools = ", ".join(f"{step.step_id} {step.concurrency or 1}" for _, step in wf.wave_pools())
            console.print(
                f"[bold]Wave:[/bold] dop run runs one wave run; unit runs at once per pool: {escape(pools)}, "
                "capped by the accounts' combined max_concurrent",
                highlight=False,
            )
        if task_provider is not None:
            _print_pool_order(wf, rules, task_provider.list_tasks(), order)
    else:
        console.print(f"[bold]Lanes:[/bold] {lanes} ({escape(lanes_source)})", highlight=False)
    adapters = ", ".join(f"{kind} {name} {version}" for kind, name, version in loaded_adapters())
    console.print(
        f"[bold]Adapters (contract {CONTRACT_VERSION}):[/bold] {escape(adapters) or 'none'}",
        markup=True,
        highlight=False,
        soft_wrap=True,
    )
    if router is None:
        try:
            resolved = resolve_harness(harness)
            source = "--harness" if harness else "the only installed harness"
            console.print(f"[bold]Harness:[/bold] {escape(resolved)} ({escape(source)})", highlight=False)
        except ValueError as exc:
            console.print(f"[bold]Harness:[/bold] [red]unresolved[/red]: {escape(str(exc))}", highlight=False)
    isolation = "on" if withheld is not None else "off"
    console.print(
        f"[bold]Enforcement:[/bold] sandbox={sandbox_name}, isolate_credentials={isolation}, "
        f"read_only={read_only}"
    )
    if withheld is not None:
        without = ", ".join(["git credential helpers", *withheld])
        console.print(f"  nodes below lane-push run without {without}", markup=False)
    console.print(
        "  server-side branch protection remains the guarantee for the main branch", markup=False
    )
    if task_provider is not None:
        can_check = "can_check_criteria" in task_provider.capabilities
        console.print(
            f"[bold]Check criteria on the board:[/bold] {'yes' if can_check else 'no'} ({escape(task_provider.name)})"
        )
        can_comment = "can_comment" in task_provider.capabilities
        comment_nodes = ", ".join(dict.fromkeys(c.node for c in wf.tasks.comments)) or "none configured"
        posts_comments = bool(wf.tasks.comments) and can_comment
        console.print(
            f"[bold]Board comments:[/bold] provider can comment: {'yes' if can_comment else 'no'} "
            f"({escape(task_provider.name)}); attempt comments of: {escape(comment_nodes)}; "
            f"comments and run summary note {'posted' if posts_comments else 'not posted'}",
            highlight=False,
            soft_wrap=True,
        )
        looped = sorted(
            {
                step.use
                for steps in wf.flows.values()
                for step in steps
                if step.use in wf.modules and step.on_findings is not None
            }
        )
        for name in looped:
            setting = wf.modules[name].residual_findings
            posts = setting == "note" and can_comment
            console.print(
                f"[bold]Residual findings of {escape(name)}:[/bold] {escape(setting)} "
                f"(provider can comment: {'yes' if can_comment else 'no'}; "
                f"note {'posted' if posts else 'not posted'})"
            )
    if report.task is not None:
        exp_str = f" · experiment={report.experiment} arm={report.arm}" if report.experiment else ""
        console.print(
            Text.assemble(
                ("Planned task: ", "bold"),
                f"{report.task.id} — {report.task.title} "
                f"(tier={report.task.tier or 'none'}, status={report.task.status}){exp_str}",
            )
        )
    for problem in report.problems:
        console.print(f"[red]Unroutable:[/red] {escape(problem)}", soft_wrap=True)
    if skipped:
        console.print("[bold]Skipped by intake:[/bold]")
        for task, reason in skipped:
            console.print(f"  {task.id}: {reason}", markup=False, highlight=False, soft_wrap=True)
    if starting:
        console.print("[bold]Admitted, would start first:[/bold]")
        for task in starting:
            console.print(f"  {task.id}", markup=False, highlight=False)
    if waiting:
        console.print("[bold]Admitted, would wait:[/bold]")
        for task, reason in waiting:
            console.print(f"  {task.id}: {reason}", markup=False, highlight=False, soft_wrap=True)
    if report.resume_run_id:
        console.print(f"[yellow]Resumable run:[/yellow] {escape(report.resume_run_id)}")
        _print_resume_plan(report.resume_plan, console)

    if report.accounts:
        ptable = Table(title="Accounts & Quotas")
        ptable.add_column("Account")
        ptable.add_column("Harness")
        ptable.add_column("Bucket")
        ptable.add_column("5h / Stop")
        ptable.add_column("7d / Stop")
        ptable.add_column("Concurrency")
        ptable.add_column("State")
        for p in report.accounts:
            state = f"[red]blocked ({escape(p.reason or '')})[/red]" if p.blocked else "[green]ready[/green]"
            if p.blocked and p.wait_seconds is not None:
                state += f" · wait {_fmt_wait(p.wait_seconds)}"
            if p.usage_note:
                state += f" · [yellow]{escape(p.usage_note)}[/yellow]"
            conc = f"{p.active}/{p.max_concurrent}" if p.max_concurrent else f"{p.active}/∞"
            ptable.add_row(
                escape(p.name),
                escape(p.harness),
                escape(p.quota_bucket or "—"),
                f"{_fmt_pct(p.five_hour_util)} / {_fmt_pct(p.stop_five_hour)}",
                f"{_fmt_pct(p.seven_day_util)} / {_fmt_pct(p.stop_seven_day)}",
                conc,
                state,
            )
        console.print(ptable)

    if pol is not None:
        if router is not None and router.route_override is not None:
            console.print(
                f"[bold]Route override for this run:[/bold] {escape(router.route_override.describe())}",
                highlight=False,
                soft_wrap=True,
            )
        rtable = Table(title=f"Routes (policy.prefer: {pol.policy.prefer}, policy.on_busy: {pol.policy.on_busy})")
        rtable.add_column("Route")
        rtable.add_column("Accounts")
        rtable.add_column("Prefer")
        rtable.add_column("On busy")
        def _marked(name: str) -> str:
            """An opt_in account as `(opt_in)` while the run holds it back, else `(--allow-harness)`."""
            account = pol.accounts.get(name) if pol is not None else None
            if router is None or account is None or not account.opt_in:
                return name
            return f"{name} ({'--allow-harness' if router.routes_automatically(account) else 'opt_in'})"

        for effective in router.effective_routes() if router is not None else []:
            replaced = " (--route)" if effective.accounts_from == "--route" else ""
            fallback_text = (
                f"; fallback: {', '.join(_marked(n) for n in effective.fallback)}" if effective.fallback else ""
            )
            source = {"route": "", "--route": " (--route)", "--prefer": " (--prefer)"}.get(
                effective.prefer_from, " (policy.prefer)"
            )
            rtable.add_row(
                escape(effective.key),
                escape(", ".join(_marked(n) for n in effective.accounts) + fallback_text + replaced),
                f"{effective.prefer}{source}",
                effective.on_busy + ("" if effective.on_busy_from == "route" else f" ({effective.on_busy_from})"),
            )
        console.print(rtable)

    stable = Table(title="Planned Nodes")
    stable.add_column("Flow")
    stable.add_column("Step")
    stable.add_column("Type")
    stable.add_column("Access")
    stable.add_column("Lock")
    stable.add_column("Prompt from")
    stable.add_column("Route")
    stable.add_column("Outputs")
    stable.add_column("When / Edges")
    for s in report.steps:
        route = "—"
        if s.harness:
            effort = f", effort {s.effort}" if s.effort else ""
            route = f"{s.account or s.harness} ({s.harness}:{s.model or 'default'}{effort})"
            if s.arm:
                route += f" [{s.arm}]"
            if s.prefer:
                route += f" by {s.prefer}"
            if s.settings:
                route += f" + settings: {', '.join(s.settings)}"
        elif s.route_alternatives:
            route = f"depends on the path: {' or '.join(s.route_alternatives)}"
        extra_parts = ([f"when: {s.when}"] if s.when else []) + s.edges
        if s.reads:
            extra_parts.insert(0, f"from: {s.reads} -> into: {', '.join(s.outputs)}")
        if s.labels:
            extra_parts.append(f"labels: {', '.join(s.labels)}")
        stable.add_row(
            Text(s.flow),
            Text(s.step_id),
            Text(s.node_type),
            Text(f"{s.access}: {s.enforcement}" if s.access else "—"),
            Text(f"{s.lock} ({s.lock_count})" if s.lock else "—"),
            Text(s.prompt_source or "—"),
            Text(route),
            Text(", ".join(s.outputs) or "—"),
            Text("; ".join(extra_parts) or "—"),
        )
    console.print(stable)

    if report.packages:
        console.print(
            f"[bold]Packages of the unit run {escape(report.resume_run_id or '')}:[/bold] "
            f"{escape(describe_packages(report.packages))}",
            highlight=False,
            soft_wrap=True,
        )
        for entry in report.left_out:
            console.print(f"  left out, parked: {escape(entry)}", highlight=False, soft_wrap=True)

    if report.worktree:
        wt = report.worktree
        wt_status = (
            ("dirty" if wt.get("dirty") else "clean")
            if wt.get("exists")
            else "not created (read-only plan)"
        )
        console.print(
            f"[bold]Worktree:[/bold] {escape(str(wt.get('provider')))} lane={escape(str(wt.get('lane')))} "
            f"path={escape(str(wt.get('path')))} state={wt_status}"
        )


@app.command()
def run(
    workflow: Annotated[
        Path | None, typer.Argument(help="Path to workflow.yaml (default: workflow from projects.toml for this repo)")
    ] = None,
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml")
    ] = None,
    only: Annotated[
        str | None,
        typer.Option("--only", help="Run this one task; without it the scheduler works through the board", autocompletion=completion.task_ids),
    ] = None,
    harness: Annotated[
        str | None,
        typer.Option("--harness", help="Explicit harness override (name of an installed harness)", autocompletion=completion.harnesses),
    ] = None,
    on_harness_switch: Annotated[
        HarnessSwitchMode | None,
        typer.Option(
            "--on-harness-switch",
            help=(
                "When resuming with another harness, or when an account limit resets beyond "
                "policy.wait_for_reset_up_to_min: park, takeover, restart"
            ),
        ),
    ] = None,
    prefer: Annotated[
        str | None,
        typer.Option(
            "--prefer",
            help=(
                "For this run, every route's preference in place of policy.prefer and the routes' own: "
                "order, least-busy, least-headroom or most-headroom"
            ),
            autocompletion=completion.preferences,
        ),
    ] = None,
    routes: Annotated[
        list[str] | None,
        typer.Option(
            "--route",
            help=(
                "For this run, the accounts of a route, and with :<prefer> its preference, as "
                "<key>=<accounts>[:<prefer>]; accounts separated by commas, key * for every route, "
                "<kind> for every tier of a kind, <kind>:<tier> over <kind>, both over *. Repeatable"
            ),
            autocompletion=completion.routes,
        ),
    ] = None,
    allow_harnesses: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-harness",
            help=(
                "For this run, the routes may take the accounts with opt_in: true on this harness, "
                "where a route lists them. Repeatable"
            ),
            autocompletion=completion.harnesses,
        ),
    ] = None,
    stop_at: Annotated[
        list[str] | None,
        typer.Option(
            "--stop-at",
            help=(
                "For this run, the quota utilisation at which the router stops picking an account, "
                "replacing its stop_at: <account>=<percent> for both windows, or "
                "<account>=<window>:<percent>[,<window>:<percent>] with windows 5h and 7d; "
                "account * for every account, an account's own entry over *. Repeatable"
            ),
            autocompletion=completion.stop_at,
        ),
    ] = None,
    on_busy: Annotated[
        str | None,
        typer.Option(
            "--on-busy",
            help=(
                "For this run, what every route does while a preferred account with quota left has no "
                "free slot, in place of policy.on_busy and the routes' own: wait (for a slot) or "
                "fallback (go on to the later accounts and the route's fallback)"
            ),
            autocompletion=completion.on_busy,
        ),
    ] = None,
    order: Annotated[
        PoolOrder | None,
        typer.Option(
            "--order",
            help=(
                "Start order of a wave run's pools, over the workflow's `order:` for this run: "
                "critical-path (the unit heading the longest dependency chain first) or board"
            ),
        ),
    ] = None,
    intake_mode: Annotated[
        PoolIntake | None,
        typer.Option(
            "--intake-mode",
            help=(
                "Whether a wave run's pools take in what the intake admits while they run, over the "
                "workflow's `intake:` for this run: live, or fixed (only the units they start with)"
            ),
        ),
    ] = None,
    concurrency: Annotated[
        int | None,
        typer.Option(
            "--concurrency",
            min=1,
            help=(
                "Units run at once for this run, over scheduler.concurrency (or over each pool's "
                "concurrency in a wave workflow), still capped by the accounts' combined max_concurrent"
            ),
        ),
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    run_id: Annotated[
        str | None, typer.Option("--run-id", help="Explicit run ID to start or resume")
    ] = None,
    tasks: Annotated[
        Path | None, typer.Option("--tasks", help="Path to tasks.yaml or Backlog.md root")
    ] = None,
    repo: Annotated[
        Path | None, typer.Option("--repo", help="Repository root")
    ] = None,
    project: ProjectOption = None,
    base_ref: Annotated[
        str,
        typer.Option(
            "--base-ref",
            help="Git base ref a new run starts from; a resumed run keeps the base it journaled at its start",
        ),
    ] = "HEAD",
    no_land: Annotated[
        bool,
        typer.Option("--no-land", help="Do not run the scheduler.land flow in this run; the lane stays as it is"),
    ] = False,
    accept_changes: Annotated[
        bool,
        typer.Option(
            "--accept-changes",
            help="Accept configuration changes since an interrupted run started when resuming under resume.on_change: stop",
        ),
    ] = False,
    log: Annotated[
        bool,
        typer.Option(
            "--log",
            help=(
                "Print each journal event live, one line each: node start with runner, model "
                "and session log path; completion with duration, tokens, cost and outputs; "
                "failures, denials, edges taken. The runner's own stream stays in the session "
                "log file named on the node's start line. Outputs print as summaries, paths "
                "relative to the run directory, lines cut to the terminal width."
            ),
        ),
    ] = False,
    log_full: Annotated[
        bool,
        typer.Option(
            "--log-full",
            help="Like --log, but print declared outputs whole as JSON and never cut a line.",
        ),
    ] = False,
    detach: Annotated[
        bool,
        typer.Option(
            "--detach",
            help=(
                "Start the scheduler in a new session, without a terminal and with stdin closed, "
                "print its pid and log file and return once it has registered; the scheduler keeps running "
                "when the calling shell ends. It writes its --log output to <runs-dir>/scheduler-<time>.log."
            ),
        ),
    ] = False,
    intake: IntakeOption = None,
) -> None:
    """Run a workflow: one task with --only, otherwise every task the intake admits, in parallel lanes.

    A workflow whose entry flow reaches a pool step runs as one wave run on a wave lane cut from
    the base: its pools start one unit run per unit the intake admits (with --only, the unit that
    holds that task), each on a unit lane that lands on the wave lane, and the wave lands once.
    dop run first continues the interrupted wave run from its journal, a started pool with the
    units it holds; it starts no new wave while a failed one is neither landed nor closed (dop
    resume continues it after you repaired its wave lane, dop close closes it).

    A workflow without a pool runs in scheduler mode. Without --only the scheduler first continues
    interrupted runs of this workflow, then starts units the intake admits and the start rule lets
    start, one lane and one run per unit, as many at once as --concurrency or scheduler.concurrency
    allows, else 1, capped by the accounts' combined max_concurrent (dop plan names the count). It
    stops when no further task is admitted and no unit runs.

    The first Ctrl-C stops a wave or scheduler softly, as dop stop does: no further unit starts,
    running units finish and land. A second Ctrl-C, or SIGTERM, leaves running sessions interrupted
    for dop run or dop resume. With --only and no pool, the first Ctrl-C does.

    With scheduler.land, a run whose entry flow ends ok runs that land flow next, in the same run
    and lane, with --only and without; --no-land skips it for this run.

    Without --policy, `$DOP_POLICY`, else ~/.config/dop/policy.yaml (falling back to
    ~/.config/dopflow/policy.yaml) is used when present. An interrupted run of
    the same workflow and task resumes automatically, and a run another process
    has in progress is refused. The run's journal is
    <runs-dir>/<run-id>/events.jsonl, each agent session's log and each exec
    node attempt's output <runs-dir>/<run-id>/logs/.
    """
    import asyncio

    from dopflow.engine import IntakeRefused, ResumeConfigChanged, StepEngine
    from dopflow.ownership import OwnedElsewhere
    from dopflow.plugins import build_task_provider
    from dopflow.schema import load_workflow
    filters = _intake_option(intake, only)
    resolved_workflow, effective_repo, resolved_project = _resolve_workflow_and_repo(
        workflow, repo, project, require_project_without_workflow=True
    )
    workflow = resolved_workflow
    repo = effective_repo
    effective_project = _effective_project(project)
    _cli_project.set(effective_project)
    runs_dir = _default_runs_dir(runs_dir, repo=repo, policy=policy, project=effective_project)
    if resolved_project is not None:
        console.print(f"[bold]Project:[/bold] {escape(resolved_project.name)}", highlight=False, soft_wrap=True)
    if order is not None and not _is_wave_workflow(workflow):
        err_console.print("[red]refused:[/red] --order applies to a wave run; this workflow has no pool step")
        raise typer.Exit(code=1)
    if intake_mode is not None and not _is_wave_workflow(workflow):
        err_console.print("[red]refused:[/red] --intake-mode applies to a wave run; this workflow has no pool step")
        raise typer.Exit(code=1)
    if intake_mode == "live" and only is not None:
        err_console.print("[red]refused:[/red] --only runs one unit, so --intake-mode live does not apply")
        raise typer.Exit(code=1)
    log = log or log_full
    if detach and only is not None:
        err_console.print("[red]run refused:[/red] --detach starts the scheduler, which runs without --only")
        raise typer.Exit(code=1)
    _note_runs_left_to_resume(runs_dir, workflow, continued=run_id)
    if not detach and _is_wave_workflow(workflow):
        if run_id is not None:
            err_console.print("[red]run refused:[/red] --run-id does not apply to a wave run")
            raise typer.Exit(code=1)
        _run_wave(
            workflow=workflow,
            policy=policy,
            only=only,
            harness=harness,
            on_harness_switch=on_harness_switch,
            order=order,
            intake_mode=intake_mode,
            concurrency=concurrency,
            prefer=prefer,
            routes=routes,
            allow_harnesses=allow_harnesses,
            stop_at=stop_at,
            on_busy=on_busy,
            runs_dir=runs_dir,
            tasks=tasks,
            repo=repo,
            project=effective_project,
            base_ref=base_ref,
            log=log,
            log_full=log_full,
            land=not no_land,
            resume=False,
            accept_changes=accept_changes,
            intake_filters=filters,
        )
        return
    if only is None:
        if run_id is not None:
            err_console.print("[red]run refused:[/red] --run-id needs --only")
            raise typer.Exit(code=1)
        if detach:
            _start_detached(
                "run",
                workflow=workflow,
                policy=policy,
                harness=harness,
                on_harness_switch=on_harness_switch,
                order=order,
                intake_mode=intake_mode,
                concurrency=concurrency,
                prefer=prefer,
                routes=routes,
                allow_harnesses=allow_harnesses,
                stop_at=stop_at,
                on_busy=on_busy,
                runs_dir=runs_dir,
                tasks=tasks,
                repo=repo,
                project=effective_project,
                base_ref=base_ref,
                log_full=log_full,
                no_land=no_land,
                accept_changes=accept_changes,
                intake_filters=filters,
            )
            return
        _schedule(
            workflow=workflow,
            policy=policy,
            harness=harness,
            on_harness_switch=on_harness_switch,
            concurrency=concurrency,
            prefer=prefer,
            routes=routes,
            allow_harnesses=allow_harnesses,
            stop_at=stop_at,
            on_busy=on_busy,
            runs_dir=runs_dir,
            tasks=tasks,
            repo=repo,
            project=effective_project,
            base_ref=base_ref,
            log=log,
            log_full=log_full,
            pick_new=True,
            land=not no_land,
            accept_changes=accept_changes,
            intake_filters=filters,
        )
        return
    try:
        wf = load_workflow(workflow)
        pol = _load_optional_policy(policy)
        task_provider = build_task_provider(
            wf, workflow_path=workflow, tasks_path=tasks, repo=repo.resolve()
        )
        sandbox = _load_policy_sandbox(pol)
        notifiers = _load_policy_notifiers(pol)
        withheld = pol.enforcement.withheld_credentials() if pol is not None else None
        ws_provider = _workspace_provider(repo, policy)
        _load_start_harnesses(pol, harness)
        override = _route_override(pol, prefer, routes, allow_harnesses, stop_at, on_busy)
    except Exception as exc:
        err_console.print(f"[red]run setup failed:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    _warn_unused_routes(wf, pol, override)

    router = _policy_router(pol, override)

    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=router,
        tasks=task_provider,
        workspace=ws_provider,
        workflow_dir=workflow.resolve().parent,
        base_ref=base_ref,
        harness_override=harness,
        on_harness_switch=on_harness_switch,
        land=not no_land,
        sandbox=sandbox,
        notifiers=notifiers,
        withheld=withheld,
        read_only=pol.enforcement.read_only if pol is not None else None,
        locks=pol.locks if pol is not None else None,
        silent_step_after_min=pol.policy.silent_step_after_min if pol is not None else None,
        workflow_path=workflow,
        policy_path=_policy_path(policy),
        on_resume_plan=lambda items: _print_resume_plan(items, console),
        on_journal_event=_log_printer(runs_dir, log=log, full=log_full, prefix_task=False),
        accept_changes=accept_changes,
        tasks_for=_tasks_for(workflow, tasks, repo),
    )

    engine.reconcile_board()  # before the run reads the task: an ended run may owe it its status
    try:
        single = asyncio.run(_until_signal(engine.run(only_task=only, run_id=run_id)))
    except IntakeRefused as exc:
        err_console.print(f"[red]run refused:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except ResumeConfigChanged as exc:
        err_console.print(f"[red]resume stopped:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except OwnedElsewhere as exc:
        err_console.print(f"[red]run refused:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        err_console.print(f"[red]run error:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    if single is None:
        err_console.print("[yellow]run stopped by signal:[/yellow] it is interrupted; dop run or dop resume continues it")
        raise typer.Exit(code=130)
    outcome = single

    badge = (
        "[green]completed[/green]"
        if outcome.ok
        else "[yellow]parked[/yellow]"
        if outcome.task_park is not None
        else ("[yellow]parked (interrupted)[/yellow]" if outcome.parked else "[red]failed[/red]")
    )
    resumed_tag = " (resumed)" if outcome.resumed else ""
    open_tag = f" open findings={outcome.state.open_findings}" if outcome.state.open_findings else ""
    console.print(
        f"run {escape(outcome.run_id)}{resumed_tag}: {badge} · "
        f"tokens={outcome.state.total_tokens} denials={outcome.state.total_denials}{open_tag} · "
        f"journal={escape(str(outcome.events_path))}"
    )
    if outcome.board_error:
        err_console.print(f"[red]board error:[/red] {escape(outcome.board_error)}", highlight=False, soft_wrap=True)
    if outcome.task_park is not None:
        # a park is no failure: the task waits for a person; only a failed board write is one
        console.print(
            f"parked ({escape(outcome.task_park.kind)}): {escape(outcome.task_park.reason)}",
            highlight=False,
            soft_wrap=True,
        )
        if outcome.error:
            err_console.print(f"[red]error:[/red] {escape(outcome.error)}", highlight=False, soft_wrap=True)
        if outcome.error or outcome.board_error:
            raise typer.Exit(code=1)
        return
    if not outcome.ok:
        if outcome.error:
            err_console.print(f"[red]error:[/red] {escape(outcome.error)}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1)


def _format_log_line(ev: JournalEvent, *, runs_dir: Path, full: bool, prefix_task: bool = True) -> str:
    from dopflow.journal import format_event
    line = format_event(ev, runs_dir=runs_dir, full=full)
    task = (getattr(ev, "task_id", None) or getattr(ev, "only_task", None)) if prefix_task else None
    return f"[{task}] {line}" if task else line


def _print_log(line: str, *, cut: bool = True) -> None:
    """Print one `--log` line; on a terminal it is cut to the terminal width, a pipe gets it whole."""
    if cut and console.is_terminal and cell_len(line) > console.width:
        line = set_cell_size(line, console.width - 1) + "…"
    console.print(line, markup=False, highlight=False, soft_wrap=True)


def _log_printer(
    runs_dir: Path, *, log: bool, full: bool, prefix_task: bool
) -> Callable[[JournalEvent], None]:
    """Prints each journal event with `--log`; a deprecated term and a changed workflow or policy
    file are warned about without it too."""
    from dopflow.journal import (
        DeprecatedTermEvent,
        KeptLaneGoneEvent,
        LandedDirtyEvent,
        LaneCommitsLeftOutEvent,
        NodeSkippedEvent,
        PolicyChangedEvent,
        ResumeConfigChangedEvent,
        RouteFallbackEvent,
        StepSilentEvent,
        WorkDiscardedEvent,
        WorkflowChangedEvent,
    )

    def emit(ev: JournalEvent) -> None:
        if log:
            # a silence report stays whole: it ends in the log path to open
            cut = not full and not isinstance(ev, StepSilentEvent)
            _print_log(_format_log_line(ev, runs_dir=runs_dir, full=full, prefix_task=prefix_task), cut=cut)
        elif isinstance(ev, DeprecatedTermEvent):
            err_console.print(
                f"[yellow]warning:[/yellow] {escape(ev.old)} is deprecated, use {escape(ev.new)} ({escape(ev.where)})",
                highlight=False,
                soft_wrap=True,
            )
        elif isinstance(ev, KeptLaneGoneEvent) and not ev.warns:
            return
        elif isinstance(
            ev,
            WorkflowChangedEvent
            | PolicyChangedEvent
            | ResumeConfigChangedEvent
            | WorkDiscardedEvent
            | NodeSkippedEvent
            | RouteFallbackEvent
            | LandedDirtyEvent
            | LaneCommitsLeftOutEvent
            | KeptLaneGoneEvent,
        ):
            err_console.print(f"[yellow]warning:[/yellow] {escape(ev.warning)}", highlight=False, soft_wrap=True)

    return emit


def _soft_stop_on_interrupt(runs_dir: Path) -> Callable[[], bool]:
    """What the first Ctrl-C of an attached wave or scheduler does: request a soft stop of this
    process and say what happens next. False when it cannot: nothing runs yet, or it stops already."""
    from dopflow.journal import read_state, scheduler_alive
    from dopflow.stops import request_stop, stop_requested

    def stop() -> bool:
        sched = read_state(runs_dir)
        if sched is None or sched.get("pid") != os.getpid() or not scheduler_alive(sched):
            return False
        if stop_requested(runs_dir, pid=os.getpid(), started_at=str(sched["started_at"])):
            return False
        request_stop(runs_dir, sched)
        _print_soft_stop(runs_dir, sched, to=err_console)
        err_console.print("Press Ctrl-C again to cancel the running sessions now.", highlight=False)
        return True

    return stop


async def _until_signal[T](coro: Coroutine[Any, Any, T], *, soft_stop: Callable[[], bool] | None = None) -> T | None:
    """Await `coro`; SIGINT, SIGTERM or a closed terminal (SIGHUP) cancels it and returns None. With
    `soft_stop`, the first SIGINT calls it instead and cancels only when it returns False. Each signal
    that cancels is noted in `processes.cancelled_by`."""
    import asyncio

    from dopflow.processes import cancelled_by

    cancelled_by.clear()
    task = asyncio.ensure_future(coro)
    loop = asyncio.get_running_loop()
    interrupted = False

    def cancel(sig: signal.Signals) -> None:
        cancelled_by.add(sig)
        task.cancel()

    def interrupt() -> None:
        nonlocal interrupted
        first, interrupted = not interrupted, True
        if not (first and soft_stop is not None and soft_stop()):
            cancel(signal.SIGINT)

    handlers: dict[signal.Signals, Callable[[], object]] = {
        signal.SIGINT: interrupt,
        signal.SIGTERM: functools.partial(cancel, signal.SIGTERM),
    }
    # node processes run in sessions of their own, so the terminal's hangup reaches only dopflow;
    # under nohup it stays ignored
    hangup: signal.Signals | None = getattr(signal, "SIGHUP", None)
    if hangup is not None and signal.getsignal(hangup) is not signal.SIG_IGN:
        handlers[hangup] = functools.partial(cancel, hangup)
    installed: list[signal.Signals] = []
    for sig, handler in handlers.items():
        try:
            loop.add_signal_handler(sig, handler)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    try:
        return await task
    except asyncio.CancelledError:
        if task.cancelled():
            return None
        raise
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        cancelled_by.clear()


def _print_pool_order(wf: WorkflowSpec, rules: Rules, board: list[Task], cli_order: PoolOrder | None) -> None:
    """The start order each pool of a wave workflow takes over the board's admitted units, with each
    unit's rank, by the function the pool calls."""
    from dopflow.rules import pool_start_order, select_tasks, unit_ranks
    admitted, _ = select_tasks(board, rules)
    by_id = {t.id: t for t in admitted}
    units = {u.id: [by_id[i] for i in u.tasks] for u in rules.units(admitted)}
    for _, step in wf.wave_pools():
        order: PoolOrder = cli_order or step.order or "critical-path"
        source = "--order" if cli_order else "workflow"
        ranks = unit_ranks(units)
        shown = ", ".join(
            f"{u} (rank {ranks[u][0]}, {ranks[u][1]} dependants)" for u in pool_start_order(units, order)
        )
        console.print(
            f"[bold]Pool {escape(step.step_id)} start order:[/bold] {order} ({source}): {escape(shown) or '—'}",
            highlight=False,
            soft_wrap=True,
        )


def _load_run_workflow(
    workflow: Path, *, resume_in: Path | None = None, wave: bool = False, waiting: bool = False, warn: bool = True
) -> WorkflowSpec:
    """`load_workflow`. With `resume_in`, the runs directory `dop resume` works on, the workflow of
    its wave run (`wave`) or of its runs outside a wave: for a file that started such a run with
    `extends`, the merged workflow of the run (`unfinished_merged_workflow`), so its name and pool
    are the ones the run started with and a resume needs none of the bases; `waiting` is that of
    `unfinished_merged_workflow`. Where no copy of such a
    run loads, the file serves if it loads and still has that kind, and each run reports its copy."""
    from dopflow.engine import unfinished_merged_workflow
    from dopflow.schema import load_workflow
    if resume_in is None:
        return load_workflow(workflow)
    try:
        started = unfinished_merged_workflow(resume_in, workflow, wave=wave, waiting=waiting)
    except RuntimeError:
        with contextlib.suppress(Exception):
            wf = load_workflow(workflow)
            if wf.is_wave == wave:
                return wf
        raise
    if started is None:
        return load_workflow(workflow)
    run_id, spec = started
    if warn:
        try:
            load_workflow(workflow)
        except Exception as exc:  # noqa: BLE001 - the run goes on without the file
            err_console.print(
                f"[yellow]warning:[/yellow] {escape(str(exc))}; "
                f"continuing with the merged workflow run {escape(run_id)} started with",
                highlight=False,
                soft_wrap=True,
            )
    return spec


def _resumable_kinds(runs_dir: Path, workflow: Path, *, waiting: bool = False) -> list[bool]:
    """The kinds of the unfinished runs the file started with `extends` that `dop resume` may
    continue now (`run_hold`): True for a wave run, then False for runs outside a wave. With
    `waiting`, a run that waits for a wave run counts too."""
    from dopflow.engine import unfinished_extends_runs
    from dopflow.journal import run_hold
    try:
        kinds = {
            state.wave_units is not None
            for journal, state in unfinished_extends_runs(runs_dir, workflow)
            if (hold := run_hold(runs_dir, journal, resume=True)) is None or (waiting and not hold.overtaken)
        }
    except Exception:  # noqa: BLE001 - the resume that follows reports a journal it cannot read
        kinds = set()
    return sorted(kinds, reverse=True)


def _resume_kinds(runs_dir: Path, workflow: Path, *, waiting: bool = False) -> list[bool]:
    """What `dop resume` starts with (`_resumable_kinds`), in that order, else the one kind the file
    declares. With `waiting`, what it may come to run, which a detached resume checks up front."""
    return _resumable_kinds(runs_dir, workflow, waiting=waiting) or [_is_wave_workflow(workflow)]


def _stopped_softly(runs_dir: Path) -> bool:
    """Whether the wave or scheduler this process ran last on `runs_dir` was asked to stop softly."""
    from dopflow.journal import read_state
    from dopflow.stops import stop_requested
    sched = read_state(runs_dir)
    return (
        sched is not None
        and sched.get("pid") == os.getpid()
        and stop_requested(runs_dir, pid=os.getpid(), started_at=str(sched.get("started_at")))
    )


@contextlib.contextmanager
def _naming_runs_left(runs_dir: Path, workflow: Path) -> Iterator[None]:
    """When the block ends, name every unfinished run the workflow file started with `extends` that
    the block did not continue and no other process runs, unit runs only when other runs completed
    what they had left to do."""
    from dopflow.engine import overtaken_unit_runs, unfinished_extends_runs
    from dopflow.journal import RunStartedEvent, run_hold
    from dopflow.ownership import run_owned

    def starts(journal: EventJournal) -> int:
        return sum(isinstance(ev, RunStartedEvent) for ev in journal.read_events())

    before: dict[str, int] = {}
    with contextlib.suppress(Exception):  # the resume reports a journal it cannot read
        before = {journal.run_id: starts(journal) for journal, _ in unfinished_extends_runs(runs_dir, workflow)}
    try:
        yield
    finally:
        with contextlib.suppress(Exception):  # must not replace how the resume ended
            for journal, state in reversed(unfinished_extends_runs(runs_dir, workflow)):
                run_id = journal.run_id
                if starts(journal) != before.get(run_id, 0) or run_owned(runs_dir, run_id):
                    continue
                named = f"wave run {run_id}" if state.wave_units is not None else f"run {run_id} of {state.only_task}"
                hold = run_hold(runs_dir, journal, resume=True)
                if hold is None:
                    why = f"was not continued; a later dop resume tries it again, dop close {run_id} closes it"
                elif hold.overtaken:
                    why = f"is not run again, as {hold.note} after it; close it with dop close {run_id}"
                else:
                    why = (
                        f"waits for wave run {hold.run_id}, which has a unit run of {state.only_task}; "
                        f"dop close {run_id} closes it"
                    )
                _warn_unfinished(named, why)
            for journal, state in overtaken_unit_runs(runs_dir, workflow):
                run_id = journal.run_id
                hold = run_hold(runs_dir, journal, resume=True)
                if hold is None or run_owned(runs_dir, run_id):
                    continue
                _warn_unfinished(
                    f"unit run {run_id} of {state.only_task}",
                    f"is not run again, as {hold.note}; close it with dop close {run_id}",
                )


def _warn_unfinished(named: str, why: str) -> None:
    err_console.print(
        f"[yellow]warning:[/yellow] {escape(named)} is still unfinished and {escape(why)}",
        highlight=False,
        soft_wrap=True,
    )


def _note_runs_left_to_resume(runs_dir: Path, workflow: Path, *, continued: str | None) -> None:
    """Say which unfinished runs of the workflow file `dop run` leaves (`runs_left_to_resume`), and
    for each whether `dop resume` continues it or it waits for a wave run (`run_hold`); `continued`
    is the run `--run-id` names, which `dop run` continues."""
    from dopflow.engine import runs_left_to_resume
    from dopflow.journal import EventJournal, run_hold
    from dopflow.schema import load_workflow
    notes: list[tuple[str, str]] = []
    try:
        wf = load_workflow(workflow)
        for run_id in runs_left_to_resume(runs_dir, workflow, name=wf.name, is_wave=wf.is_wave):
            journal = EventJournal(runs_dir / run_id)
            hold = run_hold(runs_dir, journal, resume=True)
            then = (
                f"dop resume {workflow} continues it"
                if hold is None
                else f"it waits for wave run {hold.run_id}, which has a unit run of {journal.reconstruct().only_task}"
            )
            notes.append((run_id, then))
    except Exception:  # noqa: BLE001 - the run that follows reports a file or journal it cannot read
        return
    for run_id, then in (note for note in notes if note[0] != continued):
        err_console.print(
            f"[yellow]warning:[/yellow] unfinished run {escape(run_id)} of this workflow file started with another "
            f"name or with other pool steps; dop run leaves it, {escape(then)}",
            highlight=False,
            soft_wrap=True,
        )


def _tasks_for(workflow: Path, tasks: Path | None, repo: Path) -> Callable[[WorkflowSpec], TaskProvider | None]:
    """The task provider of the workflow a resumed run started with, when it reads the board otherwise."""
    from dopflow.plugins import build_task_provider
    return lambda spec: build_task_provider(spec, workflow_path=workflow, tasks_path=tasks, repo=repo.resolve())


def _is_wave_workflow(workflow: Path) -> bool:
    """Whether the workflow file loads and its entry flow reaches a pool; a file that does not load
    is no wave workflow here, and the run's setup reports why."""
    from dopflow.schema import load_workflow
    try:
        return load_workflow(workflow).is_wave
    except Exception:  # noqa: BLE001 - the setup that follows prints the error
        return False


def _run_wave(
    *,
    workflow: Path,
    policy: Path | None,
    only: str | None,
    harness: str | None,
    on_harness_switch: HarnessSwitchMode | None,
    order: PoolOrder | None,
    intake_mode: PoolIntake | None = None,
    concurrency: int | None = None,
    runs_dir: Path,
    tasks: Path | None,
    repo: Path,
    project: str | None = None,
    base_ref: str,
    log: bool,
    log_full: bool,
    land: bool,
    resume: bool,
    prefer: str | None = None,
    routes: list[str] | None = None,
    allow_harnesses: list[str] | None = None,
    stop_at: list[str] | None = None,
    on_busy: str | None = None,
    accept_changes: bool = False,
    intake_filters: tuple[IntakeFilter, ...] = (),
) -> None:
    """`dop run` or `dop resume` on a wave workflow: one wave run, new or continued, printed with
    each unit's end. With `resume`, a new wave never starts."""
    import asyncio

    from dopflow.engine import (
        EmptyWave,
        IntakeRefused,
        NoWaveToResume,
        ResumeConfigChanged,
        StepEngine,
        WaveRefused,
    )
    from dopflow.plugins import build_task_provider
    try:
        wf = _load_run_workflow(workflow, resume_in=runs_dir if resume else None, wave=True)
        pol = _load_optional_policy(policy)
        task_provider = build_task_provider(wf, workflow_path=workflow, tasks_path=tasks, repo=repo.resolve())
        sandbox = _load_policy_sandbox(pol)
        notifiers = _load_policy_notifiers(pol)
        withheld = pol.enforcement.withheld_credentials() if pol is not None else None
        workspace = _workspace_provider(repo, policy)
        _load_start_harnesses(pol, harness)
        override = _route_override(pol, prefer, routes, allow_harnesses, stop_at, on_busy)
    except Exception as exc:
        err_console.print(f"[red]run setup failed:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    _warn_unused_routes(wf, pol, override)
    _warn_unknown_intake_keys(intake_filters, task_provider)
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=_policy_router(pol, override),
        intake_filters=intake_filters,
        tasks=task_provider,
        workspace=workspace,
        workflow_dir=workflow.resolve().parent,
        base_ref=base_ref,
        harness_override=harness,
        on_harness_switch=on_harness_switch,
        order=order,
        intake_mode=intake_mode,
        concurrency=concurrency,
        land=land,
        sandbox=sandbox,
        notifiers=notifiers,
        withheld=withheld,
        read_only=pol.enforcement.read_only if pol is not None else None,
        locks=pol.locks if pol is not None else None,
        silent_step_after_min=pol.policy.silent_step_after_min if pol is not None else None,
        workflow_path=workflow,
        policy_path=_policy_path(policy),
        on_resume_plan=lambda items: _print_resume_plan(items, console),
        on_journal_event=_log_printer(runs_dir, log=log, full=log_full, prefix_task=True),
        accept_changes=accept_changes,
        tasks_for=_tasks_for(workflow, tasks, repo),
    )
    try:
        outcome: WaveOutcome | None = asyncio.run(
            _until_signal(
                engine.run_wave(only_task=only, resume=resume), soft_stop=_soft_stop_on_interrupt(runs_dir)
            )
        )
    except (EmptyWave, NoWaveToResume) as exc:
        console.print(str(exc), highlight=False)
        return
    except (WaveRefused, IntakeRefused) as exc:
        err_console.print(f"[red]run refused:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except ResumeConfigChanged as exc:
        err_console.print(f"[red]resume stopped:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        err_console.print(f"[red]run error:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    if outcome is None:
        err_console.print(
            "[yellow]wave stopped by signal:[/yellow] the wave run and its running unit runs are interrupted; "
            "dop run or dop resume continues the wave run, dop close closes it"
        )
        raise typer.Exit(code=130)
    _print_wave(outcome)
    if not outcome.ok or any(u.status in ("failed", "closed") for u in outcome.units):
        raise typer.Exit(code=1)


def _print_wave(outcome: WaveOutcome) -> None:
    for unit in outcome.units:
        if unit.status == "interrupted":
            badge = (
                "[yellow]parked on quota[/yellow]"
                if unit.parked_account is not None or unit.parked_until is not None
                else "[yellow]parked[/yellow]"
            )
        else:
            badge = {
                "ok": "[green]completed[/green]",
                "parked": "[yellow]parked[/yellow]",
                "not_started": "[yellow]not started[/yellow]",
                "closed": "[red]closed[/red]",
            }.get(unit.status, "[red]failed[/red]")
        landed = "landed on the wave lane" if unit.landed else "not landed"
        console.print(
            f"{escape(unit.unit_id)} ({escape(unit.pool)}): {badge}, {landed} · run {escape(unit.run_id or '—')}",
            highlight=False,
            soft_wrap=True,
        )
        if unit.error:
            err_console.print(f"  [red]error:[/red] {escape(unit.error)}", highlight=False, soft_wrap=True)
        if unit.board_error:
            err_console.print(f"  [red]board error:[/red] {escape(unit.board_error)}", highlight=False, soft_wrap=True)
    badge = (
        "[green]completed[/green]"
        if outcome.ok
        else "[yellow]parked (interrupted)[/yellow]"
        if outcome.parked
        else "[red]failed[/red]"
    )
    console.print(
        f"wave run {escape(outcome.run_id)}: {badge}{', landed' if outcome.landed else ''} · "
        f"journal={escape(str(outcome.events_path))}",
        highlight=False,
        soft_wrap=True,
    )
    if outcome.land_skipped:
        console.print(escape(outcome.land_skipped), highlight=False, soft_wrap=True)
    if outcome.error:
        err_console.print(f"[red]error:[/red] {escape(outcome.error)}", highlight=False, soft_wrap=True)
    if outcome.board_error:
        err_console.print(f"[red]board error:[/red] {escape(outcome.board_error)}", highlight=False, soft_wrap=True)


def _scheduler_setup(
    *,
    workflow: Path,
    policy: Path | None,
    tasks: Path | None,
    repo: Path,
    project: str | None = None,
    harness: str | None,
    prefer: str | None = None,
    routes: list[str] | None = None,
    allow_harnesses: list[str] | None = None,
    stop_at: list[str] | None = None,
    on_busy: str | None = None,
    resume_in: Path | None = None,
    wave: bool = False,
    waiting: bool = False,
) -> tuple[
    WorkflowSpec, PolicySpec | None, TaskProvider, WorkspaceProvider, SandboxProvider | None, list[str] | None
]:
    """Load what the scheduler needs: workflow, policy, task board, workspace, sandbox, withheld
    credentials; the harnesses it can route to (`_load_start_harnesses`); and that `--prefer`,
    `--route`, `--allow-harness`, `--stop-at` and `--on-busy` fit the policy.

    `resume_in`, `wave` and `waiting` are those of `_load_run_workflow`, for a `dop resume`.
    A setup that fails prints `run setup failed` and exits 1.
    """
    from dopflow.plugins import build_task_provider
    try:
        wf = _load_run_workflow(workflow, resume_in=resume_in, wave=wave, waiting=waiting)
        pol = _load_optional_policy(policy)
        task_provider = build_task_provider(
            wf, workflow_path=workflow, tasks_path=tasks, repo=repo.resolve()
        )
        sandbox = _load_policy_sandbox(pol)
        withheld = pol.enforcement.withheld_credentials() if pol is not None else None
        workspace = _workspace_provider(repo, policy)
        _load_start_harnesses(pol, harness)
        override = _route_override(pol, prefer, routes, allow_harnesses, stop_at, on_busy)
    except Exception as exc:
        err_console.print(f"[red]run setup failed:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    _warn_unused_routes(wf, pol, override)
    if task_provider is None:
        err_console.print("[red]run setup failed:[/red] the scheduler needs a task board (--tasks)")
        raise typer.Exit(code=1)
    return wf, pol, task_provider, workspace, sandbox, withheld


def _schedule(
    *,
    workflow: Path,
    policy: Path | None,
    harness: str | None,
    on_harness_switch: HarnessSwitchMode | None,
    runs_dir: Path,
    tasks: Path | None,
    repo: Path,
    project: str | None = None,
    base_ref: str,
    log: bool,
    log_full: bool = False,
    pick_new: bool,
    land: bool,
    concurrency: int | None = None,
    prefer: str | None = None,
    routes: list[str] | None = None,
    allow_harnesses: list[str] | None = None,
    stop_at: list[str] | None = None,
    on_busy: str | None = None,
    accept_changes: bool = False,
    intake_filters: tuple[IntakeFilter, ...] = (),
) -> None:
    import asyncio

    from dopflow.engine import StepEngine
    from dopflow.scheduler import Scheduler, SchedulerRefused
    wf, pol, task_provider, workspace, sandbox, withheld = _scheduler_setup(
        workflow=workflow, policy=policy, tasks=tasks, repo=repo, project=project, harness=harness, prefer=prefer, routes=routes,
        allow_harnesses=allow_harnesses, stop_at=stop_at, on_busy=on_busy, resume_in=None if pick_new else runs_dir,
    )
    _warn_unknown_intake_keys(intake_filters, task_provider)
    router = _policy_router(pol, _route_override(pol, prefer, routes, allow_harnesses, stop_at, on_busy))
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=router,
        intake_filters=intake_filters,
        tasks=task_provider,
        workspace=workspace,
        workflow_dir=workflow.resolve().parent,
        base_ref=base_ref,
        harness_override=harness,
        on_harness_switch=on_harness_switch,
        land=land,
        sandbox=sandbox,
        notifiers=_load_policy_notifiers(pol),
        withheld=withheld,
        read_only=pol.enforcement.read_only if pol is not None else None,
        locks=pol.locks if pol is not None else None,
        silent_step_after_min=pol.policy.silent_step_after_min if pol is not None else None,
        workflow_path=workflow,
        policy_path=_policy_path(policy),
        on_resume_plan=lambda items: _print_resume_plan(items, console),
        on_journal_event=_log_printer(runs_dir, log=log, full=log_full, prefix_task=True),
        accept_changes=accept_changes,
        tasks_for=_tasks_for(workflow, tasks, repo),
    )
    scheduler = Scheduler(engine, tasks=task_provider, pick_new=pick_new, concurrency=concurrency)
    try:
        outcome: SchedulerOutcome | None = asyncio.run(
            _until_signal(scheduler.run(), soft_stop=_soft_stop_on_interrupt(runs_dir))
        )
    except SchedulerRefused as exc:
        err_console.print(f"[red]run refused:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        err_console.print(f"[red]run error:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc

    if outcome is None:
        err_console.print(
            "[yellow]scheduler stopped by signal:[/yellow] running sessions are interrupted; "
            "dop run or dop resume continues them"
        )
        raise typer.Exit(code=130)
    for unit in outcome.units:
        if unit.status == "interrupted":
            badge = (
                "[yellow]parked on quota[/yellow]"
                if unit.parked_account is not None or unit.parked_until is not None
                else "[yellow]parked[/yellow]"
            )
        else:
            badge = {
                "ok": "[green]completed[/green]",
                "parked": "[yellow]parked[/yellow]",
            }.get(unit.status, "[red]failed[/red]")
        line = (
            f"{escape(unit.unit_id)}: {badge} · run {escape(unit.run_id or '—')}"
            f"{' (resumed)' if unit.resumed else ''}"
        )
        console.print(line, highlight=False, soft_wrap=True)
        if unit.task_park is not None:
            console.print(
                f"  parked ({escape(unit.task_park.kind)}): {escape(unit.task_park.reason)}",
                highlight=False,
                soft_wrap=True,
            )
        if unit.error:
            err_console.print(f"  [red]error:[/red] {escape(unit.error)}", highlight=False, soft_wrap=True)
        if unit.board_error:
            err_console.print(f"  [red]board error:[/red] {escape(unit.board_error)}", highlight=False, soft_wrap=True)
    console.print(f"scheduler stopped: {escape(outcome.stop_reason)}", highlight=False, soft_wrap=True)
    if not outcome.ok:
        raise typer.Exit(code=1)


def _start_detached(
    command: Literal["run", "resume"],
    *,
    workflow: Path,
    policy: Path | None,
    harness: str | None,
    on_harness_switch: HarnessSwitchMode | None,
    order: PoolOrder | None = None,
    intake_mode: PoolIntake | None = None,
    concurrency: int | None = None,
    prefer: str | None = None,
    routes: list[str] | None = None,
    allow_harnesses: list[str] | None = None,
    stop_at: list[str] | None = None,
    on_busy: str | None = None,
    runs_dir: Path,
    tasks: Path | None,
    repo: Path,
    project: str | None = None,
    base_ref: str,
    log_full: bool,
    no_land: bool,
    accept_changes: bool = False,
    kinds: Sequence[bool] = (False,),
    intake_filters: tuple[IntakeFilter, ...] = (),
) -> None:
    """Start `dop <command>` with --log as a scheduler in a new session and print its pid and log file.

    Returns once that scheduler has registered itself in `<runs-dir>/scheduler.json`. One that ends
    before it does prints the end of its log and exits with its exit code.

    The scheduler gets no controlling terminal and a closed stdin; stdout and stderr go to
    `<runs-dir>/scheduler-<time>.log`. It runs in the current directory with the same options;
    `<runs-dir>/scheduler.json` names its pid, so dop status and dop tail follow it.
    """
    from dopflow.engine import resumed_workflows
    from dopflow.journal import read_state, scheduler_alive
    from dopflow.scheduler import units_refusal
    # a setup the scheduler refuses fails here, not only in the log; a resume checks each of `kinds`
    interactive_steps: list[tuple[str, str, str]] = []
    for wave in kinds if command == "resume" else (False,):
        wf, _, task_provider, *_ = _scheduler_setup(
            workflow=workflow, policy=policy, tasks=tasks, repo=repo, project=project, harness=harness, prefer=prefer, routes=routes,
            allow_harnesses=allow_harnesses, stop_at=stop_at, on_busy=on_busy, resume_in=runs_dir if command == "resume" else None,
            wave=wave,
            waiting=True,
        )
        refusal = None if wf.is_wave else units_refusal(wf)
        if refusal is not None:
            err_console.print(f"[red]run refused:[/red] {escape(refusal)}", highlight=False, soft_wrap=True)
            raise typer.Exit(code=1)
        # a resume reads the settings of one run per kind, yet each run outside a wave goes on with its own workflow
        specs = resumed_workflows(runs_dir, workflow, wf) if command == "resume" and not wave else [wf]
        for spec in specs:
            interactive_steps += [step for step in spec.interactive_steps() if step not in interactive_steps]
    if intake_filters:  # `dop run` only, which sets up one kind
        _warn_unknown_intake_keys(intake_filters, task_provider)
    if interactive_steps:
        blocking = [node_id for node_id, _, mode in interactive_steps if mode == "fail"]
        if blocking:
            err_console.print(
                f"[red]run refused:[/red] --detach cannot run interactive step(s) with on_detached: fail: "
                f"{escape(', '.join(blocking))}",
                highlight=False,
                soft_wrap=True,
            )
            raise typer.Exit(code=1)
        listed = ", ".join(f"{node_id} (on_detached: {mode})" for node_id, _, mode in interactive_steps)
        err_console.print(
            f"[yellow]warning:[/yellow] detached run has interactive step(s): {escape(listed)}",
            highlight=False,
            soft_wrap=True,
        )
    other = read_state(runs_dir)
    if other is not None and scheduler_alive(other):
        err_console.print(
            f"[red]run refused:[/red] another scheduler (pid {other.get('pid')}) is running on {escape(str(runs_dir))}",
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    # -P: a module name in the working directory must not shadow an installed module
    argv = [sys.executable, "-P", "-m", "dopflow", command, str(workflow.resolve())]
    argv += ["--runs-dir", str(runs_dir.resolve()), "--repo", str(repo.resolve()), "--base-ref", base_ref]
    if project is not None:
        argv += ["--project", project]
    argv.append("--log-full" if log_full else "--log")
    if policy is not None:
        argv += ["--policy", str(policy.resolve())]
    if tasks is not None:
        argv += ["--tasks", str(tasks.resolve())]
    if harness is not None:
        argv += ["--harness", harness]
    if on_harness_switch is not None:
        argv += ["--on-harness-switch", on_harness_switch]
    if order is not None:
        argv += ["--order", order]
    if intake_mode is not None:
        argv += ["--intake-mode", intake_mode]
    if concurrency is not None:
        argv += ["--concurrency", str(concurrency)]
    if prefer is not None:
        argv += ["--prefer", prefer]
    for entry in routes or []:
        argv += ["--route", entry]
    for name in allow_harnesses or []:
        argv += ["--allow-harness", name]
    for entry in stop_at or []:
        argv += ["--stop-at", entry]
    if on_busy is not None:
        argv += ["--on-busy", on_busy]
    for clause in intake_filters:
        argv += ["--intake", str(clause)]
    if no_land:
        argv.append("--no-land")
    if accept_changes:
        argv.append("--accept-changes")
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = (runs_dir / f"scheduler-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{os.getpid()}.log").resolve()
    with log_path.open("ab") as out:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    code = _await_registration(proc, runs_dir, before=other)
    if code is None:
        console.print(f"scheduler started detached: pid {proc.pid}", highlight=False, soft_wrap=True)
        console.print(f"log: {escape(str(log_path))}", highlight=False, soft_wrap=True)
        return
    tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-_DETACH_LOG_LINES:]
    for line in tail:
        err_console.print(line, markup=False, highlight=False, soft_wrap=True)
    code = code if code >= 0 else 128 - code  # a signal reads as a shell reports it
    err_console.print(f"scheduler did not start: exit {code}", highlight=False, soft_wrap=True)
    console.print(f"log: {escape(str(log_path))}", highlight=False, soft_wrap=True)
    raise typer.Exit(code=code)


_DETACH_LOG_LINES = 20


def _await_registration(
    proc: subprocess.Popen[bytes], runs_dir: Path, *, before: dict[str, Any] | None
) -> int | None:
    """Wait until the detached scheduler has written `scheduler.json` or has ended. None once it has
    registered, also when it has ended since; else its exit code. `before` is the state found
    before it started, which a reused pid does not count."""
    from dopflow.journal import read_state
    while True:
        code = proc.poll()
        # read after the poll, so what an ended child wrote counts
        state = read_state(runs_dir)
        if state is not None and state != before and state.get("pid") == proc.pid:
            return None
        if code is not None:
            return code
        time.sleep(0.05)


@app.command()
def resume(
    workflow: Annotated[
        Path | None, typer.Argument(help="Path to workflow.yaml (default: workflow from projects.toml for this repo)")
    ] = None,
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml")
    ] = None,
    harness: Annotated[
        str | None,
        typer.Option("--harness", help="Explicit harness override (name of an installed harness)", autocompletion=completion.harnesses),
    ] = None,
    on_harness_switch: Annotated[
        HarnessSwitchMode | None,
        typer.Option(
            "--on-harness-switch",
            help=(
                "When resuming with another harness, or when an account limit resets beyond "
                "policy.wait_for_reset_up_to_min: park, takeover, restart"
            ),
        ),
    ] = None,
    prefer: Annotated[
        str | None,
        typer.Option(
            "--prefer",
            help=(
                "For this run, every route's preference in place of policy.prefer and the routes' own: "
                "order, least-busy, least-headroom or most-headroom"
            ),
            autocompletion=completion.preferences,
        ),
    ] = None,
    routes: Annotated[
        list[str] | None,
        typer.Option(
            "--route",
            help=(
                "For this run, the accounts of a route, and with :<prefer> its preference, as "
                "<key>=<accounts>[:<prefer>]; accounts separated by commas, key * for every route, "
                "<kind> for every tier of a kind, <kind>:<tier> over <kind>, both over *. Repeatable"
            ),
            autocompletion=completion.routes,
        ),
    ] = None,
    allow_harnesses: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-harness",
            help=(
                "For this run, the routes may take the accounts with opt_in: true on this harness, "
                "where a route lists them. Repeatable"
            ),
            autocompletion=completion.harnesses,
        ),
    ] = None,
    stop_at: Annotated[
        list[str] | None,
        typer.Option(
            "--stop-at",
            help=(
                "For this run, the quota utilisation at which the router stops picking an account, "
                "replacing its stop_at: <account>=<percent> for both windows, or "
                "<account>=<window>:<percent>[,<window>:<percent>] with windows 5h and 7d; "
                "account * for every account, an account's own entry over *. Repeatable"
            ),
            autocompletion=completion.stop_at,
        ),
    ] = None,
    on_busy: Annotated[
        str | None,
        typer.Option(
            "--on-busy",
            help=(
                "For this run, what every route does while a preferred account with quota left has no "
                "free slot, in place of policy.on_busy and the routes' own: wait (for a slot) or "
                "fallback (go on to the later accounts and the route's fallback)"
            ),
            autocompletion=completion.on_busy,
        ),
    ] = None,
    order: Annotated[
        PoolOrder | None,
        typer.Option(
            "--order",
            help=(
                "Start order of a wave run's pools, over the workflow's `order:` for this run: "
                "critical-path (the unit heading the longest dependency chain first) or board"
            ),
        ),
    ] = None,
    intake_mode: Annotated[
        PoolIntake | None,
        typer.Option(
            "--intake-mode",
            help=(
                "Whether a wave run's pools take in what the intake admits while they run, over the "
                "workflow's `intake:` for this run: live, or fixed (only the units they start with)"
            ),
        ),
    ] = None,
    concurrency: Annotated[
        int | None,
        typer.Option(
            "--concurrency",
            min=1,
            help=(
                "Units run at once for this run, over scheduler.concurrency (or over each pool's "
                "concurrency in a wave workflow), still capped by the accounts' combined max_concurrent"
            ),
        ),
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    tasks: Annotated[
        Path | None, typer.Option("--tasks", help="Path to tasks.yaml or Backlog.md root")
    ] = None,
    repo: Annotated[
        Path | None, typer.Option("--repo", help="Repository root")
    ] = None,
    project: ProjectOption = None,
    base_ref: Annotated[
        str,
        typer.Option(
            "--base-ref",
            help="Git base ref a new run starts from; a resumed run keeps the base it journaled at its start",
        ),
    ] = "HEAD",
    log: Annotated[bool, typer.Option("--log", help="Print each journal event live, as dop run --log")] = False,
    log_full: Annotated[
        bool, typer.Option("--log-full", help="Like --log, with outputs whole, as dop run --log-full")
    ] = False,
    no_land: Annotated[
        bool,
        typer.Option("--no-land", help="Do not run the scheduler.land flow in this run; the lane stays as it is"),
    ] = False,
    accept_changes: Annotated[
        bool,
        typer.Option(
            "--accept-changes",
            help="Accept configuration changes since an interrupted run started when resuming under resume.on_change: stop",
        ),
    ] = False,
    detach: Annotated[
        bool,
        typer.Option(
            "--detach",
            help=(
                "Start the scheduler in a new session, without a terminal and with stdin closed, "
                "print its pid and log file and return once it has registered; the scheduler keeps running "
                "when the calling shell ends. It writes its --log output to <runs-dir>/scheduler-<time>.log."
            ),
        ),
    ] = False,
) -> None:
    """Continue every interrupted run of the workflow in parallel lanes, without picking new tasks.

    A wave workflow continues its interrupted wave run, or else its failed wave run once you
    repaired the wave lane, from the journal; it starts no new wave. A workflow file with extends
    continues the unfinished runs it started, as what they started as: the wave run, then the runs
    outside a wave. A run another process has in progress is refused."""
    resolved_workflow, effective_repo, resolved_project = _resolve_workflow_and_repo(
        workflow, repo, project, require_project_without_workflow=False
    )
    workflow = resolved_workflow
    repo = effective_repo
    effective_project = _effective_project(project)
    _cli_project.set(effective_project)
    runs_dir = _default_runs_dir(runs_dir, repo=repo, policy=policy, project=effective_project)
    if resolved_project is not None:
        console.print(f"[bold]Project:[/bold] {escape(resolved_project.name)}", highlight=False, soft_wrap=True)
    kinds = _resume_kinds(runs_dir, workflow)
    for option, value in (("--order", order), ("--intake-mode", intake_mode)):
        if value is not None and True not in kinds:
            why = "no wave run of this workflow waits" if _is_wave_workflow(workflow) else "this workflow has no pool step"
            err_console.print(f"[red]refused:[/red] {option} applies to a wave run; {why}")
            raise typer.Exit(code=1)
    if detach:
        _start_detached(
            "resume",
            kinds=_resume_kinds(runs_dir, workflow, waiting=True),
            workflow=workflow,
            policy=policy,
            harness=harness,
            on_harness_switch=on_harness_switch,
            order=order,
            intake_mode=intake_mode,
            concurrency=concurrency,
            prefer=prefer,
            routes=routes,
            allow_harnesses=allow_harnesses,
            stop_at=stop_at,
            on_busy=on_busy,
            runs_dir=runs_dir,
            tasks=tasks,
            repo=repo,
            project=effective_project,
            base_ref=base_ref,
            log_full=log_full,
            no_land=no_land,
            accept_changes=accept_changes,
        )
        return

    def continue_wave() -> None:
        _run_wave(
            workflow=workflow,
            policy=policy,
            only=None,
            harness=harness,
            on_harness_switch=on_harness_switch,
            order=order,
            intake_mode=intake_mode,
            concurrency=concurrency,
            prefer=prefer,
            routes=routes,
            allow_harnesses=allow_harnesses,
            stop_at=stop_at,
            on_busy=on_busy,
            runs_dir=runs_dir,
            tasks=tasks,
            repo=repo,
            project=effective_project,
            base_ref=base_ref,
            log=log or log_full,
            log_full=log_full,
            land=not no_land,
            resume=True,
            accept_changes=accept_changes,
        )

    def continue_lanes() -> None:
        _schedule(
            workflow=workflow,
            policy=policy,
            harness=harness,
            on_harness_switch=on_harness_switch,
            concurrency=concurrency,
            prefer=prefer,
            routes=routes,
            allow_harnesses=allow_harnesses,
            stop_at=stop_at,
            on_busy=on_busy,
            runs_dir=runs_dir,
            tasks=tasks,
            repo=repo,
            project=effective_project,
            base_ref=base_ref,
            log=log or log_full,
            log_full=log_full,
            pick_new=False,
            land=not no_land,
            accept_changes=accept_changes,
        )

    status = 0

    def run_part(part: Callable[[], None]) -> None:
        nonlocal status
        try:
            part()
        except typer.Exit as exc:
            if exc.exit_code == 130:  # a signal ends the whole resume
                raise
            status = exc.exit_code

    with _naming_runs_left(runs_dir, workflow):
        lanes = False in kinds
        if True in kinds:
            run_part(continue_wave)
            # the wave may have overtaken the runs outside it, or ended the wait of one
            lanes = not _stopped_softly(runs_dir) and False in _resumable_kinds(runs_dir, workflow)
        if lanes:
            run_part(continue_lanes)
    if status:
        raise typer.Exit(code=status)


def _soft_stop_units(runs_dir: Path, sched: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The units a soft stop of the process `sched` names lets finish, and the waiting ones it holds
    back: those of the open pool over the wave's own units, or of the scheduler."""
    from dopflow.engine.wave import WAVE_UNITS
    from dopflow.journal import EventJournal, open_pool_pass
    units = sched.get("units") or {}
    running = [u for u, info in units.items() if info.get("status") in ("running", "waiting")]
    if not sched.get("wave"):
        return running, [str(t["id"]) for t in sched.get("waiting") or []]
    journal = EventJournal(runs_dir / str(sched["wave"]))
    active = open_pool_pass(journal.read_events()) if journal.events_path.is_file() else None
    if active is None or active[1].started.items != WAVE_UNITS:
        return running, []
    pool = active[1]
    return running, [u for u in pool.units if u not in pool.unit_ends and u not in pool.unit_runs]


def _print_soft_stop(runs_dir: Path, sched: dict[str, Any], *, to: Console) -> None:
    running, waiting = _soft_stop_units(runs_dir, sched)
    after = "then the wave runs its remaining steps and lands" if sched.get("wave") else "then the scheduler ends"
    lines = [
        f"[yellow]stopping:[/yellow] {escape(', '.join(running))} {'finish' if len(running) > 1 else 'finishes'} "
        f"and {'land' if len(running) > 1 else 'lands'}, {after}"
        if running
        else f"[yellow]stopping:[/yellow] no unit runs, {after}",
        f"not started, left on the board for the next run: {escape(', '.join(waiting))}" if waiting else "",
        "dop stop --undo starts units again, dop stop --now cancels the running sessions",
    ]
    for line in filter(None, lines):
        to.print(line, highlight=False, soft_wrap=True)


@app.command()
def stop(
    now: Annotated[
        bool, typer.Option("--now", help="Cancel the running sessions; dop resume continues them")
    ] = False,
    undo: Annotated[
        bool, typer.Option("--undo", help="Take a soft stop back while the wave or scheduler still runs")
    ] = False,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Stop the running wave or scheduler: start no further unit, let the running ones finish and land.

    A wave then runs its remaining steps and lands. Waiting units keep their board status, so the
    next run takes them. Works on a detached run too; in an attached one the first Ctrl-C does the same.
    """
    from dopflow.journal import read_state, scheduler_alive
    from dopflow.processes import terminate_dop
    from dopflow.stops import request_stop, stop_requested
    runs_dir = _default_runs_dir(runs_dir)
    try:
        if now and undo:
            raise ValueError("pass --now or --undo, not both")
        sched = read_state(runs_dir)
        if sched is None or not scheduler_alive(sched):
            raise ValueError(f"no wave or scheduler is running on {runs_dir}")
        pid = int(sched["pid"])
        if now:
            terminate_dop(pid, sched.get("process"))
        elif not sched.get("soft_stop"):
            raise ValueError(
                f"the running process (pid {pid}) predates dop stop; dop stop --now cancels its sessions, "
                "dop resume continues them"
            )
        else:
            stopping = stop_requested(runs_dir, pid=pid, started_at=str(sched["started_at"]))
            if undo and not stopping:
                raise ValueError("no soft stop to undo")
            if undo or not stopping:
                request_stop(runs_dir, sched, undo=undo)
    except (ValueError, OSError) as exc:
        err_console.print(f"[red]stop failed:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from exc
    if now:
        console.print(
            f"cancelling the running sessions of pid {pid}; dop resume continues them", highlight=False, soft_wrap=True
        )
    elif undo:
        console.print("soft stop undone: waiting units start again", highlight=False)
    else:
        _print_soft_stop(runs_dir, sched, to=console)


@app.command()
def close(
    run_id: Annotated[str, typer.Argument(help="Run id to mark closed", autocompletion=completion.closable_run_ids)],
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    reason: Annotated[
        str | None, typer.Option("--reason", "-r", help="Optional reason for closing the run")
    ] = None,
) -> None:
    """Mark an unfinished run closed so `dop run` and `dop resume` skip it.

    Appends a `run_closed` event to the run's journal. Its lane, keep refs and journal stay.
    Closing a wave run closes its open unit runs as well. A run in progress is refused.
    """
    from dopflow.actor import ActorMissing
    from dopflow.journal import RunCloseError, close_run, open_unit_runs
    runs_dir = _default_runs_dir(runs_dir)
    units = open_unit_runs(runs_dir, run_id) if "/" not in run_id and run_id not in (".", "..") else []
    try:
        state, changed = close_run(runs_dir, run_id, reason=reason, repo=Path.cwd())
    except (RunCloseError, ActorMissing) as exc:
        err_console.print(f"[red]close failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    if not changed:
        console.print(
            f"run {run_id} is already closed · workflow={state.workflow} task={state.only_task or '—'}",
            markup=False,
            highlight=False,
        )
    else:
        reason_str = f" · {escape(state.closed_reason)}" if state.closed_reason else ""
        console.print(
            f"run {escape(run_id)} [dim]closed[/dim] · workflow={escape(state.workflow)} "
            f"task={escape(state.only_task or '—')}{reason_str} · lane, refs and journal stay",
            highlight=False,
            soft_wrap=True,
        )
    for unit_journal, unit_state in units:
        console.print(
            f"unit run {escape(unit_journal.run_id)} [dim]closed[/dim] with its wave · "
            f"task={escape(unit_state.only_task or '—')}",
            highlight=False,
            soft_wrap=True,
        )


@app.command()
def move(
    task_id: Annotated[str, typer.Argument(help="Task id of the waiting unit to move", autocompletion=completion.task_ids)],
    workflow: Annotated[
        Path, typer.Option("--workflow", "-w", help="Path to workflow.yaml")
    ] = Path("workflow.yaml"),
    tasks: Annotated[
        Path | None, typer.Option("--tasks", help="Path to tasks.yaml or Backlog.md root")
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Name the overlaps and record nothing")
    ] = False,
) -> None:
    """Lift the path rule for one waiting unit: the next free lane starts it once its dependencies
    are met, beside running units whose paths it overlaps; its landing may conflict and run the
    resolve flow.

    Names the running units and paths the unit overlaps and journals a `unit_moved` event in
    `<runs-dir>/moves.jsonl`; a running scheduler picks the move up. The move holds until a
    scheduler starts the unit.
    """
    from dopflow.journal import EventJournal, open_pool_pass, read_state, scheduler_alive
    from dopflow.moves import UnitMovedEvent, append_move, path_overlaps
    from dopflow.plugins import build_task_provider
    from dopflow.schema import load_workflow
    runs_dir = _default_runs_dir(runs_dir, repo=repo)
    try:
        wf = load_workflow(workflow)
        task_provider = build_task_provider(
            wf, workflow_path=workflow, tasks_path=tasks, repo=repo.resolve()
        )
        if task_provider is None:
            raise ValueError("the workflow reads no task board")
        task = task_provider.get_task(task_id)
        board = task_provider.list_tasks()
    except Exception as exc:
        err_console.print(f"[red]move failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    rules = wf.rules()
    reason = rules.intake(task)
    if reason is not None:
        err_console.print(f"[red]move failed:[/red] the intake skips {escape(task.id)}: {escape(reason)}", soft_wrap=True)
        raise typer.Exit(code=1)
    # running: what the board shows in progress and the units a live scheduler or wave runs (as `dop plan`)
    on_lanes: set[str] = set()
    sched = read_state(runs_dir)
    if sched is not None and scheduler_alive(sched):
        units = sched.get("units") or {}
        on_lanes = {k for k, u in units.items() if isinstance(u, dict) and u.get("status") == "running"}
        if sched.get("wave"):
            wave_journal = EventJournal(runs_dir / str(sched["wave"]))
            if wave_journal.events_path.is_file():
                active = open_pool_pass(wave_journal.read_events())
                if active is not None:
                    _, pool_pass = active
                    for uid in list(on_lanes):
                        on_lanes.update(pool_pass.unit_tasks.get(uid, [uid]))
    if task.status == "in_progress" or task.id in on_lanes:
        err_console.print(f"[red]move failed:[/red] {escape(task.id)} runs already", soft_wrap=True)
        raise typer.Exit(code=1)
    running = [t for t in board if t.status == "in_progress" or t.id in on_lanes]
    overlaps = path_overlaps(task, running)
    if overlaps:
        console.print(f"{task.id} would run beside running units whose paths it overlaps:", markup=False, highlight=False)
        for o in overlaps:
            console.print(f"  {o.task_id}: {o.path} overlaps {o.theirs}", markup=False, highlight=False)
    else:
        console.print(f"{task.id} overlaps no running unit's paths", markup=False, highlight=False)
    if wf.tasks.conflict_rule != "hard-paths":
        console.print(f"tasks.conflict_rule is {wf.tasks.conflict_rule}: no task waits for paths", highlight=False)
    waits = rules.start(task, board, [], provider=task_provider)
    if waits is not None:
        console.print(f"it still waits: {escape(waits)}", highlight=False)
    if dry_run:
        console.print("dry run: nothing recorded", highlight=False)
        return
    append_move(runs_dir, UnitMovedEvent(task_id=task.id, status=task.status, overlaps=overlaps))
    console.print(
        f"moved {task.id}: the next free lane starts it despite overlapping paths "
        f"(journaled in {runs_dir / 'moves.jsonl'})",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


@app.command()
def reset(
    task_id: Annotated[str, typer.Argument(help="Task id whose edge round counts to start from 1 again", autocompletion=completion.task_ids)],
    workflow: Annotated[
        Path, typer.Option("--workflow", "-w", help="Path to workflow.yaml")
    ] = Path("workflow.yaml"),
    tasks: Annotated[
        Path | None, typer.Option("--tasks", help="Path to tasks.yaml or Backlog.md root")
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    reason: Annotated[
        str | None, typer.Option("--reason", "-r", help="Optional reason for resetting the task's rounds")
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Start a task's edge round counts from 1 again on its next run.

    Journals a `rounds_reset` event in `<runs-dir>/resets.jsonl`, under the id as the workflow's
    board spells it; an id the board does not know is refused, and so is a workflow that names
    `tasks.provider` while no board is found. The next `dop run` of the task
    consumes it, journals `rounds_reset` in its own `events.jsonl`, and starts each edge's round
    count at 0 (the first edge taken counts as 1).
    """
    from dopflow.plugins import build_task_provider
    from dopflow.resets import TaskResetEvent, append_reset, resets_path
    from dopflow.schema import load_workflow
    runs_dir = _default_runs_dir(runs_dir, repo=repo)
    try:
        wf = load_workflow(workflow)
        task_provider = build_task_provider(wf, workflow_path=workflow, tasks_path=tasks, repo=repo.resolve())
        if task_provider is not None:
            task_id = task_provider.get_task(task_id).id
        elif "provider" in wf.tasks.model_fields_set:
            raise ValueError(
                f"no task board was found for tasks.provider {wf.tasks.provider}; "
                "name the repository with --repo or the board with --tasks"
            )
    except Exception as exc:
        err_console.print(f"[red]reset failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    append_reset(runs_dir, TaskResetEvent(task_id=task_id, reason=reason))
    reason_str = f" · {escape(reason)}" if reason else ""
    console.print(
        f"reset edge rounds for {escape(task_id)}{reason_str}; "
        f"the next run starts from 1 (journaled in {escape(str(resets_path(runs_dir)))})",
        highlight=False,
        soft_wrap=True,
    )


def _running_wave_pool(runs_dir: Path) -> tuple[EventJournal, dict[str, Any], str, PoolPass]:
    """The running wave journal, live `scheduler.json`, open pool node id and `PoolPass`; raises
    `ValueError` when no wave runs or no pool is open (including after the pool ended)."""
    from dopflow.journal import (
        EventJournal,
        PoolEndedEvent,
        open_pool_pass,
        read_state,
        scheduler_alive,
    )
    sched = read_state(runs_dir)
    if sched is None or not scheduler_alive(sched) or not sched.get("wave"):
        raise ValueError(f"no wave is running on {runs_dir}")
    wave_id = str(sched["wave"])
    journal = EventJournal(runs_dir / wave_id)
    if not journal.events_path.is_file():
        raise ValueError(f"wave run {wave_id} has no journal under {runs_dir}")
    events = journal.read_events()
    state = journal.reconstruct()
    if state.status in {"completed", "failed", "closed"}:
        raise ValueError(f"wave run {wave_id} has ended ({state.status})")
    active = open_pool_pass(events)
    if active is None:
        ended = [ev for ev in events if isinstance(ev, PoolEndedEvent)]
        if ended:
            raise ValueError(f"pool '{ended[-1].node_id}' has ended")
        raise ValueError(f"no pool is running in wave {wave_id}")
    return journal, sched, active[0], active[1]


def _resolve_pool_unit(pool: PoolPass, task_id: str) -> str | None:
    """The unit id in `pool` matching `task_id` (as unit id or as one of its tasks), or None."""
    if task_id in pool.units:
        return task_id
    for uid in pool.units:
        if task_id in pool.unit_tasks.get(uid, [uid]):
            return uid
    return None


def _running_unit_run(pool: PoolPass, sched: dict[str, Any], unit_id: str) -> str | None:
    """The unit run id of `unit_id` when it has started and not ended, else None."""
    if unit_id in pool.unit_ends:
        return None
    if run_id := pool.unit_runs.get(unit_id):
        return run_id
    info = (sched.get("units") or {}).get(unit_id)
    if isinstance(info, dict) and info.get("status") == "running":
        return str(info.get("run_id") or "") or None
    return None


def _wave_policy(journal: EventJournal) -> Path | None:
    """The policy file the wave run last started with, None when it named none that is still there."""
    from dopflow.journal import RunStartedEvent
    for ev in reversed(journal.read_events()):
        if isinstance(ev, RunStartedEvent):
            path = Path(ev.policy_file.path) if ev.policy_file is not None else None
            return path if path is not None and path.is_file() else None
    return None


def _wave_workflow(journal: EventJournal, workflow: Path | None) -> tuple[Path, WorkflowSpec]:
    """`workflow`, else the workflow file the wave run last started from, loaded. For the file the
    wave started from, a workflow with `extends` is the merged one the wave runs."""
    from dopflow.engine import journaled_spec
    from dopflow.journal import RunStartedEvent
    from dopflow.schema import load_workflow
    events = journal.read_events()
    if workflow is None:
        for ev in reversed(events):
            if isinstance(ev, RunStartedEvent) and ev.workflow_file is not None and (
                cand := Path(ev.workflow_file.path)
            ).is_file():
                workflow = cand
                break
    path = workflow or Path("workflow.yaml")
    first = next((ev for ev in events if isinstance(ev, RunStartedEvent)), None)
    if first is not None and first.workflow_file is not None and first.workflow_file.path == str(path.resolve()):
        started_with = journaled_spec(journal.run_dir, events)
        if started_with is not None:
            return path, started_with
    return path, load_workflow(path)


def _wave_rules(journal: EventJournal, wf: WorkflowSpec) -> Rules:
    """The rules the running wave of `journal` takes tasks in by: those of `wf`, narrowed by the
    `--intake` filters the wave started with."""
    from dopflow.rules import filtered, parse_intake_filters

    return filtered(wf.rules(), parse_intake_filters(journal.reconstruct().intake_filters))


@wave_app.command("add")
def wave_add(
    task_id: Annotated[str, typer.Argument(help="Task id whose unit to add to the running pool", autocompletion=completion.task_ids)],
    workflow: Annotated[
        Path | None,
        typer.Option("--workflow", "-w", help="Path to workflow.yaml (defaults to the running wave's)"),
    ] = None,
    tasks: Annotated[
        Path | None, typer.Option("--tasks", help="Path to tasks.yaml or Backlog.md root")
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Add the unit holding `task_id` to the running pool; the intake must admit it."""
    from dopflow.plugins import build_task_provider
    from dopflow.rules import in_dependency_order, select_tasks
    from dopflow.wave_commands import WaveAddCommand, append_wave_command
    runs_dir = _default_runs_dir(runs_dir, repo=repo)
    try:
        journal, _, node_id, pool = _running_wave_pool(runs_dir)
        wf_path, wf = _wave_workflow(journal, workflow)
        task_provider = build_task_provider(
            wf, workflow_path=wf_path, tasks_path=tasks, repo=repo.resolve()
        )
        if task_provider is None:
            raise ValueError("the workflow reads no task board")
        task = task_provider.get_task(task_id)
        rules = _wave_rules(journal, wf)
        if (reason := rules.intake(task)) is not None:
            raise ValueError(f"the intake does not admit {task.id}: {reason}")
        admitted, _ = select_tasks(task_provider.list_tasks(), rules)
        formed = [u for u in rules.units(admitted) if task.id in u.tasks]
        if not formed:
            raise ValueError(f"{task.id} formed no admitted unit")
        unit = formed[0]
        if unit.id in pool.units:
            raise ValueError(f"unit {unit.id} is already in pool '{node_id}'")
        by_id = {t.id: t for t in admitted}
        ordered = [t.id for t in in_dependency_order([by_id[i] for i in unit.tasks])]
    except Exception as exc:
        err_console.print(f"[red]wave add failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    append_wave_command(
        journal.run_dir,
        WaveAddCommand(node_id=node_id, unit=unit.id, task_id=task.id, tasks=ordered),
    )
    console.print(
        f"added {unit.id} to pool '{node_id}' of wave {journal.run_id}",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


@wave_app.command("update")
def wave_update(
    policy: Annotated[bool, typer.Option("--policy", help="Take the wave's policy file as it is now")] = False,
    prompts: Annotated[bool, typer.Option("--prompts", help="Take the workflow's prompt files as they are now")] = False,
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Have the running wave take the policy or the prompt files as they are now; running sessions
    go on. A wave keeps both as they were at its start until then."""
    from dopflow.journal import read_state, scheduler_alive
    from dopflow.wave_commands import (
        WaveUpdateCommand,
        WaveUpdateDone,
        append_wave_update,
        read_wave_updates,
    )

    try:
        if not policy and not prompts:
            raise ValueError("name what to take: --policy, --prompts or both")
        runs_dir = _default_runs_dir(runs_dir, repo=repo)
        sched = read_state(runs_dir)
        if sched is None or not scheduler_alive(sched) or not sched.get("wave"):
            raise ValueError(f"no wave is running on {runs_dir}")
        if "update" not in (sched.get("wave_commands") or []):
            raise ValueError(f"the scheduler of wave {sched['wave']} (pid {sched.get('pid')}) predates wave update")
        run_dir = runs_dir / str(sched["wave"])
        command = WaveUpdateCommand(policy=policy, prompts=prompts)
        append_wave_update(run_dir, command)
        done = None
        while done is None:
            done = next(
                (e for e in read_wave_updates(run_dir) if isinstance(e, WaveUpdateDone) and e.id == command.id), None
            )
            if done is None:
                if not scheduler_alive(sched):
                    raise ValueError(f"wave {sched['wave']} ended before it took the update")
                time.sleep(0.1)
        if done.reason is not None:
            raise ValueError(done.reason)
    except Exception as exc:
        err_console.print(f"[red]wave update failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    for change in done.changes or ["nothing changed"]:
        console.print(change, markup=False, highlight=False, soft_wrap=True)


@wave_app.command("refresh")
def wave_refresh(
    workflow: Annotated[
        Path | None,
        typer.Option("--workflow", "-w", help="Path to workflow.yaml (defaults to the running wave's)"),
    ] = None,
    tasks: Annotated[
        Path | None, typer.Option("--tasks", help="Path to tasks.yaml or Backlog.md root")
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Take what the intake admits now into the running pool: new units, new tasks of landed units,
    and parked or otherwise not landed units whose task passes the intake again."""
    from dopflow.engine.wave import WAVE_UNITS
    from dopflow.journal import existing_lane_tasks
    from dopflow.plugins import build_task_provider
    from dopflow.rules import select_tasks
    from dopflow.wave_commands import (
        WaveRefreshCommand,
        append_wave_command,
        stopped_task,
        units_to_load,
        units_to_take_back,
    )
    runs_dir = _default_runs_dir(runs_dir, repo=repo)
    try:
        journal, sched, node_id, pool = _running_wave_pool(runs_dir)
        if "refresh" not in (sched.get("wave_commands") or []):
            raise ValueError(
                f"the scheduler of wave {journal.run_id} (pid {sched.get('pid')}) predates wave refresh; "
                "add single units it has not held with dop wave add, or let the next wave take them"
            )
        wf_path, wf = _wave_workflow(journal, workflow)
        task_provider = build_task_provider(wf, workflow_path=wf_path, tasks_path=tasks, repo=repo.resolve())
        if task_provider is None:
            raise ValueError("the workflow reads no task board")
        rules = _wave_rules(journal, wf)
        admitted, _ = select_tasks(task_provider.list_tasks(), rules)
        ended = {
            u: pool.unit_tasks.get(u, [u])
            for u in pool.units
            if (end := pool.unit_ends.get(u)) is not None and not end.landed
        }
        formed = {u.id: u.tasks for u in rules.units(admitted)}
        loads = "load" in sched["wave_commands"]  # an older scheduler only takes ended units back
        back = units_to_take_back(
            ended,
            formed,
            {t.id: list(t.dependencies) for t in admitted},
            pool.landed_tasks(),
            stopped={
                u: stopped_task(runs_dir, pool.unit_ends[u].run_id, held)
                for u, held in ended.items()
                if pool.unit_ends[u].status != "not_started"
            }
            if loads
            else None,
            kept=existing_lane_tasks(
                runs_dir,
                _workspace_provider(Path(sched["repo"]) if sched.get("repo") else repo, _wave_policy(journal)),
            )
            if loads and wf.units.by != "task"
            else None,
        )
        new = (
            units_to_load(formed, pool.units, pool.landed_units(), pool.held_tasks())
            if loads and pool.started.items == WAVE_UNITS
            else {}
        )
        if not back and not new:
            raise ValueError(f"the intake admits no new unit and none that did not land for pool '{node_id}'")
    except Exception as exc:
        err_console.print(f"[red]wave refresh failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    append_wave_command(journal.run_dir, WaveRefreshCommand(node_id=node_id))
    for unit_id, task_ids in new.items():
        console.print(f"{unit_id}: new: {', '.join(task_ids)}", markup=False, highlight=False, soft_wrap=True)
    for unit_id in ended:
        note = (
            f"back: {', '.join(back[unit_id])}"
            if unit_id in back
            else "stays out: the intake does not admit the task it stopped at, or it waits for a task that stays out"
        )
        console.print(f"{unit_id} {note}", highlight=False, soft_wrap=True, markup=False)


@wave_app.command("drop")
def wave_drop(
    task_id: Annotated[str, typer.Argument(help="Task id or unit id of the waiting unit to drop", autocompletion=completion.pool_units)],
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Remove a waiting unit from the running pool; refuses a unit that already started and names
    its unit run."""
    from dopflow.wave_commands import WaveDropCommand, append_wave_command
    runs_dir = _default_runs_dir(runs_dir)
    try:
        journal, sched, node_id, pool = _running_wave_pool(runs_dir)
        unit_id = _resolve_pool_unit(pool, task_id)
        if unit_id is None:
            raise ValueError(f"{task_id} is not in pool '{node_id}'")
        if (ended := pool.unit_ends.get(unit_id)) is not None:
            run_note = f" (unit run {ended.run_id})" if ended.run_id else ""
            raise ValueError(f"unit {unit_id} already ended ({ended.status}){run_note}")
        if (unit_run := _running_unit_run(pool, sched, unit_id)) is not None:
            raise ValueError(
                f"unit {unit_id} is running (unit run {unit_run}); drop only removes a unit that has not started"
            )
    except Exception as exc:
        err_console.print(f"[red]wave drop failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    append_wave_command(journal.run_dir, WaveDropCommand(node_id=node_id, unit=unit_id))
    console.print(
        f"dropped {unit_id} from pool '{node_id}' of wave {journal.run_id}",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


@wave_app.command("move")
def wave_move(
    task_id: Annotated[str, typer.Argument(help="Task id or unit id of the waiting unit to move", autocompletion=completion.pool_units)],
    up: Annotated[bool, typer.Option("--up", help="Move the unit one place earlier in the start order")] = False,
    down: Annotated[bool, typer.Option("--down", help="Move the unit one place later in the start order")] = False,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Change a waiting unit's place in the running pool's start order; dependencies and the path
    rule still apply."""
    from dopflow.wave_commands import WaveMoveCommand, append_wave_command
    runs_dir = _default_runs_dir(runs_dir)
    try:
        if up == down:
            raise ValueError("pass either --up or --down")
        journal, sched, node_id, pool = _running_wave_pool(runs_dir)
        unit_id = _resolve_pool_unit(pool, task_id)
        if unit_id is None:
            raise ValueError(f"{task_id} is not in pool '{node_id}'")
        if (ended := pool.unit_ends.get(unit_id)) is not None:
            run_note = f" (unit run {ended.run_id})" if ended.run_id else ""
            raise ValueError(f"unit {unit_id} already ended ({ended.status}){run_note}")
        if (unit_run := _running_unit_run(pool, sched, unit_id)) is not None:
            raise ValueError(f"unit {unit_id} is running (unit run {unit_run}); move applies only to waiting units")
    except Exception as exc:
        err_console.print(f"[red]wave move failed:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    direction: Literal["up", "down"] = "up" if up else "down"
    append_wave_command(journal.run_dir, WaveMoveCommand(node_id=node_id, unit=unit_id, direction=direction))
    console.print(
        f"moved {unit_id} {direction} in pool '{node_id}' of wave {journal.run_id}",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


@contextlib.contextmanager
def _raw_keys() -> Iterator[int | None]:
    """Put stdin in cbreak mode for key reads; yield its fd, or None when that is not possible."""
    try:
        import termios
        import tty
    except ImportError:
        yield None
        return
    try:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        yield None
        return
    try:
        tty.setcbreak(fd)
        yield fd
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def _burst_header_parts(policy_path: Path | None) -> list[str]:
    """Read optional burst profile, spend, and live slot counts without importing `dop_burst`."""
    import yaml
    parts: list[str] = []
    resolved = _policy_path(policy_path)
    burst_cfg: dict[str, Any] | None = None
    if resolved is not None and resolved.is_file():
        try:
            raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("burst"), dict):
                burst_cfg = raw["burst"]
        except (OSError, yaml.YAMLError):
            burst_cfg = None

    cache_raw = os.environ.get("DOP_BURST_CACHE_DIR")
    cache_dir = Path(cache_raw).expanduser() if cache_raw else Path.home() / ".cache" / "dop" / "burst"
    profile: str | None = os.environ.get("DOP_BURST_PROFILE") or None
    if profile is None and (cache_dir / "policy-state.json").is_file():
        try:
            st = json.loads((cache_dir / "policy-state.json").read_text(encoding="utf-8"))
            if isinstance(st, dict) and isinstance(st.get("profile"), str):
                profile = st["profile"]
        except (OSError, json.JSONDecodeError, ValueError):
            profile = None
    if profile is None and burst_cfg is not None:
        dp = burst_cfg.get("default_profile")
        if isinstance(dp, str) and dp:
            profile = dp
    if burst_cfg is not None:
        parts.append(f"burst {profile or 'default'}")

    cost_file = cache_dir / "cost.jsonl"
    if cost_file.is_file():
        today_prefix = time.strftime("%Y-%m-%d", time.gmtime())
        month_prefix = today_prefix[:7]
        day_usd = 0.0
        month_usd = 0.0
        for line in cost_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            ts = str(entry.get("timestamp", ""))
            val = entry.get("cost_usd")
            if not isinstance(val, int | float):
                continue
            if ts.startswith(today_prefix):
                day_usd += float(val)
            if ts.startswith(month_prefix):
                month_usd += float(val)
        parts.append(f"today ${day_usd:.2f} · month ${month_usd:.2f}")

    runs_cache = cache_dir / "runs"
    if runs_cache.is_dir():
        active_local = 0
        active_remote = 0
        waiting_local = 0
        for note_file in runs_cache.glob("*.json"):
            try:
                note = json.loads(note_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            pid = note.get("pid")
            if not isinstance(pid, int) or pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            if note.get("mode") == "remote":
                active_remote += 1
            elif note.get("state") == "waiting":
                waiting_local += 1
            else:
                active_local += 1
        if active_local or active_remote or waiting_local:
            parts.append(f"runs {active_local}L/{active_remote}R/{waiting_local}W")

    try:
        load1 = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
        parts.append(f"load {load1:.1f}/{cpus}")
    except OSError:
        pass
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for mline in meminfo.read_text(encoding="utf-8").splitlines():
                if mline.startswith("MemAvailable:"):
                    avail_gib = int(mline.split()[1]) / (1024 * 1024)
                    parts.append(f"RAM {avail_gib:.1f} GiB")
                    break
        except (OSError, ValueError):
            return parts
    return parts


def _status_context(runs_dir: Path, policy_path: Path | None = None) -> dict[str, Any]:
    """Build compact yard-tui `[context]` payload (`stages` and `next`) from `status_json` and burst cache."""
    from dopflow.scheduler import status_json
    data = status_json(runs_dir)
    units = data.get("units", [])
    waiting = data.get("waiting", [])
    accounts = data.get("accounts", [])
    running_n = sum(1 for u in units if u.get("status") == "running")
    failed_n = sum(1 for u in units if u.get("status") == "failed")
    done_n = sum(1 for u in units if u.get("status") in {"ok", "completed"})
    blocked_n = sum(1 for a in accounts if a.get("blocked"))
    live = bool(data.get("live"))

    stages: list[dict[str, str]] = [
        {"name": data.get("workflow") or "idle", "state": "active" if live else ("failed" if failed_n else ("done" if done_n else "todo"))},
        {"name": f"lanes ({running_n})", "state": "active" if running_n else ("done" if done_n and not live else "todo")},
        {"name": f"waiting ({len(waiting)})", "state": "active" if waiting else "todo"},
        {"name": f"accounts ({len(accounts) - blocked_n}/{len(accounts)})", "state": "failed" if accounts and blocked_n == len(accounts) else ("done" if accounts else "todo")},
    ]
    summary_parts = [
        f"{'live' if live else 'idle'}: {running_n} running, {len(waiting)} waiting, {done_n} done"
        + (f", {failed_n} failed" if failed_n else ""),
        *_burst_header_parts(policy_path),
    ]
    return {"stages": stages, "next": " · ".join(summary_parts)}


def _watch_status(runs_dir: Path) -> None:
    """`dop status --json --watch`: ends on an interrupt and once nobody reads its output."""
    from dopflow.status_rows import watch_status

    out = sys.stdout.fileno()
    poll = select.poll()
    poll.register(out, 0)  # a pipe whose reader is gone reports an error without being asked for one

    def write(line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    try:
        watch_status(runs_dir, write, closed=lambda: bool(poll.poll(0)))
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), out)  # the flush at exit has somewhere to go


def _other_landed_dirty(
    runs_dir: Path, sched: dict[str, Any] | None, wave_journal: EventJournal | None, *, shown: str
) -> list[str]:
    """The `landed_dirty` warnings of the last scheduler's units and of the wave, apart from run
    `shown`, whose warnings `dop status` prints itself."""
    from dopflow.journal import EventJournal, LandedDirtyEvent
    from dopflow.wave_view import unit_run_journals
    units: dict[str, dict[str, Any]] = (sched or {}).get("units") or {}
    journals = {str(u["run_id"]): EventJournal(runs_dir / str(u["run_id"])) for u in units.values() if u.get("run_id")}
    if wave_journal is not None:
        for journal in (wave_journal, *unit_run_journals(runs_dir, wave_journal.run_id)):
            journals[journal.run_id] = journal
    return [
        ev.warning
        for run_id, journal in sorted(journals.items())
        if run_id != shown
        for ev in journal.reconstruct().warning_events
        if isinstance(ev, LandedDirtyEvent)
    ]


@app.command()
def status(
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    project: ProjectOption = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the scheduler, or else the latest run, as one JSON object, once")
    ] = False,
    watch: Annotated[
        bool,
        typer.Option("--watch", help="With --json, stay open and print the object again as one line after each change"),
    ] = False,
    context: Annotated[
        bool,
        typer.Option("--context", help="With --json, print compact `{stages, next}` header summary for yard-tui"),
    ] = False,
) -> None:
    """Show the running scheduler, or else the latest run reconstructed from `events.jsonl`, and any unfinished runs.

    While a scheduler runs: a compact header with progress bar and totals, active lanes with flow
    breadcrumbs and recent session activity, accounts with quota bars, waiting tasks, recent events
    and unfinished runs, redrawn every two seconds on a terminal (scroll with arrows/PgUp/PgDn/Home/End/j/k,
    toggle sections with `d`/`u`/`t`/`e`, `s` stops softly as `dop stop` does and a second `s` undoes
    it, `q` leaves) and printed once otherwise. Either view lists the account and lock slots in use by
    every run on the machine. `--json`
    prints one object once, also on a terminal: workflow, live, started_at, updated_at,
    stopped_at, stop_reason, units, waiting and accounts, slots while a run on the machine holds one,
    and for a console `rows`, one per unit with its step, times, cost and detail lines, and `summary`,
    the lines above them; without a live scheduler it describes the latest run with `live: false`, and
    with no runs the empty object, apart from slots. `--json --watch` prints that object as one line at
    once and again after each change, until it is interrupted or nobody reads it. `--json --context`
    prints `{stages, next}` including optional burst profile/cost state and host load. Reads the files
    under the runs directory and of the machine's slots directory (`$XDG_STATE_HOME/dopflow/slots`,
    else `~/.local/state/dopflow/slots`), and only `s` writes one, under the runs directory.
    """
    from dopflow.journal import (
        ResumeConfigChangedEvent,
        attempt_ref,
        find_latest_run,
        find_unfinished_runs,
        format_duration,
        members_now,
        members_text,
        read_state,
        runner_label,
        scheduler_alive,
        waiting_reason,
        waiting_text,
    )
    from dopflow.ownership import run_owned
    from dopflow.scheduler import render_status, render_wave, unfinished_runs_table
    from dopflow.status_scroll import ScrollView, read_key
    from dopflow.status_view import (
        StatusOptions,
        live_footer,
        live_lock_wait,
        live_quota_wait,
        quota_wait_text,
        silent_step_warnings,
        slots_in_use,
        slots_text,
        soft_stop_state,
    )
    from dopflow.stops import request_stop
    from dopflow.wave_view import build_wave_view, running_or_latest_wave
    effective_project = _effective_project(project)
    resolved_project = _resolve_cli_project(None, effective_project)
    runs_dir = _default_runs_dir(runs_dir, project=effective_project)
    if watch and (not as_json or context):
        raise typer.BadParameter("--watch goes with --json, and without --context")
    if watch:
        _watch_status(runs_dir)
        return
    if as_json and context:
        typer.echo(json.dumps(_status_context(runs_dir), ensure_ascii=False, indent=2))
        return
    if as_json:
        from dopflow.status_rows import status_document

        doc = status_document(runs_dir)
        if resolved_project is not None:
            doc = {"project": resolved_project.name, **doc}
        typer.echo(json.dumps(doc, ensure_ascii=False, indent=2))
        return
    sched = read_state(runs_dir)
    if sched is not None and scheduler_alive(sched):
        if not console.is_terminal:
            if resolved_project is not None:
                console.print(f"[bold]Project:[/bold] {escape(resolved_project.name)}", highlight=False, soft_wrap=True)
            console.print(render_status(runs_dir, sched))
            return
        # The alternate screen keeps redraws out of the scrollback even after a resize; a frame
        # taller than the window scrolls with the keys, toggle keys switch sections immediately,
        # and the last frame is printed once after leaving the screen.
        opts = StatusOptions(show_done=False, show_unfinished=False, show_tail=True, show_events=True)
        frame = render_status(runs_dir, sched, options=opts)
        view = ScrollView(frame, footer=live_footer(opts, stopping=soft_stop_state(runs_dir, sched)))
        try:
            with _raw_keys() as fd, Live(view, console=console, auto_refresh=False, screen=True) as live:
                while sched is not None and scheduler_alive(sched):
                    deadline = time.monotonic() + 2
                    while (left := deadline - time.monotonic()) > 0:
                        if fd is None:
                            time.sleep(2)
                            break
                        key = read_key(fd, left)
                        if key == "quit":
                            raise KeyboardInterrupt
                        if key == "toggle_done":
                            opts.show_done = not opts.show_done
                        elif key == "toggle_unfinished":
                            opts.show_unfinished = not opts.show_unfinished
                        elif key == "toggle_tail":
                            opts.show_tail = not opts.show_tail
                        elif key == "toggle_events":
                            opts.show_events = not opts.show_events
                        elif key == "toggle_stop":
                            if (stopping := soft_stop_state(runs_dir, sched)) is not None:
                                request_stop(runs_dir, sched, undo=stopping)
                        elif key is not None:
                            view.scroll(key)
                            live.refresh()
                            continue
                        if key is not None:
                            frame = render_status(runs_dir, sched, options=opts)
                            view.frame = frame
                            view.footer = live_footer(opts, stopping=soft_stop_state(runs_dir, sched))
                            live.refresh()
                    sched = read_state(runs_dir) or sched
                    frame = render_status(runs_dir, sched, options=opts)
                    view.frame = frame
                    view.footer = live_footer(opts, stopping=soft_stop_state(runs_dir, sched))
                    live.refresh()
        except KeyboardInterrupt:
            pass
        except OSError as exc:
            err_console.print(f"[red]status failed:[/red] {escape(str(exc))}", highlight=False, soft_wrap=True)
            raise typer.Exit(code=1) from exc
        console.print(frame)
        return
    journal = find_latest_run(runs_dir)
    if journal is None:
        if used := slots_in_use():
            console.print(slots_text(used))
        if resolved_project is not None:
            err_console.print(
                f"[yellow]no runs found for project {escape(resolved_project.name)} in[/yellow] {escape(str(runs_dir))}"
            )
        else:
            err_console.print(f"[yellow]no runs found in[/yellow] {escape(str(runs_dir))}")
        raise typer.Exit(code=1)

    if resolved_project is not None:
        console.print(f"[bold]Project:[/bold] {escape(resolved_project.name)}", highlight=False, soft_wrap=True)
    wave_journal, _ = running_or_latest_wave(runs_dir)
    if wave_journal is not None:
        console.print(render_wave(build_wave_view(runs_dir, wave_journal)))
    state = journal.reconstruct()
    silent_in_wave = (
        silent_step_warnings(wave_journal.run_dir, wave_journal.reconstruct())
        if wave_journal is not None and wave_journal.run_id != state.run_id
        else []
    )
    color = {
        "completed": "green",
        "failed": "red",
        "parked": "yellow",
        "interrupted": "yellow",
        "running": "cyan",
        "closed": "dim",
    }[state.status]
    console.print(
        f"[bold]Run:[/bold] {escape(state.run_id)} · workflow={escape(str(state.workflow))} "
        f"task={escape(state.only_task or '—')} · status=[{color}]{state.status}[/{color}] · "
        f"resumes={state.resumes}"
    )
    console.print(
        f"tokens={state.total_tokens} (cached={state.total_cached_tokens}) · "
        f"cost={state.cost_text} · denials={state.total_denials} · duration={format_duration(state.duration_ms)}"
    )
    if state.park is not None:
        console.print(
            f"[yellow]Parked:[/yellow] {escape(state.park.kind)} · {escape(state.park.reason)}",
            highlight=False,
            soft_wrap=True,
        )
    elif state.status == "interrupted" and (wait := waiting_reason(state)):
        console.print(
            f"[yellow]Parked:[/yellow] {escape(wait)}",
            highlight=False,
            soft_wrap=True,
        )
    members = members_now(state) if run_owned(runs_dir, journal.run_id) else []
    if members:
        console.print(
            f"[cyan]Parallel:[/cyan] {escape(members_text(members))}", highlight=False, soft_wrap=True
        )
    elif lock_wait := live_lock_wait(runs_dir, journal.run_id, state):
        console.print(f"[yellow]Waiting:[/yellow] {escape(lock_wait.text)}", highlight=False, soft_wrap=True)
    elif quota_wait := live_quota_wait(runs_dir, journal.run_id, state):
        text = quota_wait_text(quota_wait, time.time())
        console.print(f"[yellow]Waiting:[/yellow] {escape(text)}", highlight=False, soft_wrap=True)
    if state.error:
        console.print(f"[red]Error:[/red] {escape(state.error)}", highlight=False, soft_wrap=True)
    if state.closed_reason:
        console.print(f"[dim]Closed:[/dim] {escape(state.closed_reason)}", highlight=False, soft_wrap=True)
    for ev in state.warning_events:
        if isinstance(ev, ResumeConfigChangedEvent):
            console.print(f"[dim]{escape(ev.summary)}[/dim]", highlight=False, soft_wrap=True)
        else:
            console.print(f"[yellow]Warning:[/yellow] {escape(ev.warning)}", highlight=False, soft_wrap=True)

    for warning in [*silent_step_warnings(journal.run_dir, state), *silent_in_wave]:
        console.print(f"[yellow]Warning:[/yellow] {escape(warning)}", highlight=False, soft_wrap=True)

    for warning in _other_landed_dirty(runs_dir, sched, wave_journal, shown=state.run_id):
        console.print(f"[yellow]Warning:[/yellow] {escape(warning)}", highlight=False, soft_wrap=True)

    table = Table(title="Nodes", title_justify="left", box=box.SIMPLE_HEAD, padding=(0, 1))
    table.add_column("Attempt")
    table.add_column("Type")
    table.add_column("Status")
    table.add_column("Route")
    table.add_column("Session")
    table.add_column("Tokens")
    table.add_column("Denials")
    for key in state.node_order:
        rec = state.nodes.get(key)
        if rec is None:
            continue
        # the attempt's own runner: harness, effort and the model it reported (else the requested one)
        runner = runner_label(rec.harness, rec.actual_model or rec.model, rec.effort)
        if runner and not rec.actual_model and rec.model:
            runner += " (requested)"
        route = runner or "—"
        if runner and rec.account:
            route += f" · {rec.account}"
        if rec.arm:
            route += f" [{rec.arm}]"
        table.add_row(
            # the header names the run
            escape(attempt_ref(None, rec.task_id, rec.step_id, rec.attempt)),
            rec.node_type,
            escape(f"waiting: {waiting_text(rec)}" if rec.status == "waiting" and rec.waiting_reason else rec.status),
            escape(route),
            escape(rec.session_id or "—"),
            str(rec.tokens),
            str(rec.denials),
        )
    console.print(table)
    if used := slots_in_use():
        console.print(slots_text(used))
    unfinished = find_unfinished_runs(runs_dir)
    if unfinished:
        console.print(unfinished_runs_table(unfinished))


@app.command()
def tail(
    run_id: Annotated[
        str | None,
        typer.Argument(
            help="Run id (default: the one open run, else the run that started last)", show_default=False,
            autocompletion=completion.run_ids,
        ),
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
) -> None:
    """Follow a run: one line per journal event and per step of its agent sessions, as they arrive.

    Journal events print as `dop run --log` prints them. Each agent node's session log is followed
    from the node's start, one line per step (tool call, first line of assistant text) as the
    node's runner adapter decodes it; a runner without a decoder shows its raw log lines. Lines are
    cut to the terminal width on a terminal. Exits after `run_completed` (of a resumed run the last
    one), at once for a run that already completed, after printing it whole. A run without `run_completed` is followed until
    Ctrl-C, so a `dop resume` of it shows; after two minutes without a new line, stderr says the run
    may be interrupted. Reads only files under the runs directory.

    A wave run is followed with its unit runs: their events and session lines come in arrival
    order, each line starting with `[<unit>]`, and the wave's own lines without it; it ends with the
    wave run.

    Without a run id, follows the one open run: a run without `run_completed`, counting only the
    live scheduler's runs while a scheduler runs. With two or more open runs it lists them (run id,
    task, current node) and exits with code 2; pass a run id. With none open it prints the run that
    started last.
    """
    from dopflow.harnesses import harness_log_decoder
    from dopflow.journal import (
        EventJournal,
        current_node,
        find_run_to_follow,
        format_event,
        members_now,
    )
    from dopflow.tail import Quiet, SessionLine, UnitItem, follow_run, follow_wave
    runs_dir = _default_runs_dir(runs_dir)
    if run_id is None:
        chosen, open_runs = find_run_to_follow(runs_dir)
        if chosen is None and open_runs:
            err_console.print(f"{len(open_runs)} open runs; pass a run id: dop tail <run-id>", markup=False)
            for journal, state in open_runs:
                at = ", ".join(m.node_id for m in members_now(state)) or current_node(state) or "—"
                err_console.print(
                    f"  {journal.run_id}  task={state.only_task or '—'}  node={at}",
                    markup=False,
                    highlight=False,
                )
            raise typer.Exit(code=2)
        if chosen is None:
            err_console.print(f"[yellow]no run found in[/yellow] {escape(str(runs_dir))}")
            raise typer.Exit(code=1)
        run_dir = chosen.run_dir
    else:
        run_dir = runs_dir / run_id
        if not (run_dir / "events.jsonl").is_file():
            err_console.print(f"[yellow]no run {escape(run_id)} in[/yellow] {escape(str(runs_dir))}")
            raise typer.Exit(code=1)

    decoders: dict[str, Callable[[str], str | None] | None] = {}

    def decoder_for(harness: str) -> Callable[[str], str | None] | None:
        if harness not in decoders:
            decoders[harness] = harness_log_decoder(harness)
        return decoders[harness]

    try:
        is_wave = EventJournal(run_dir).reconstruct().wave_units is not None
        follow = follow_wave if is_wave else follow_run
        for item in follow(run_dir, decoder_for=decoder_for):
            unit = None
            if isinstance(item, UnitItem):
                unit, item = item.unit, item.item
            tag = f"[{unit}] " if unit else ""
            if isinstance(item, Quiet):
                err_console.print(
                    f"no new lines for {round(item.seconds)}s and no run_completed: the run may be "
                    "interrupted (or a session runs a long command); dop resume continues an "
                    "interrupted run, Ctrl-C stops dop tail",
                    markup=False,
                    highlight=False,
                    soft_wrap=True,
                )
            elif isinstance(item, SessionLine):
                _print_log(f"{tag}{'':8} {'session':<16} {item.node_id} {item.text}")
            else:
                _print_log(tag + format_event(item, runs_dir=runs_dir))
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None


def _read_feedback(
    flag: Path | None, *, repo: Path | None = None, policy: Path | None = None
) -> FeedbackFile | None:
    """The feedback file `--feedback`, `$DOP_FEEDBACK` or `paths.feedback` names, None when it does not
    exist; a line that is no verdict is named on stderr and left out."""
    from dopflow.feedback import read_feedback
    feedback = read_feedback(_feedback_path(flag, repo=repo, policy=policy))
    if feedback is not None and feedback.skipped:
        err_console.print(
            f"[yellow]{escape(str(feedback.path))}: lines {', '.join(map(str, feedback.skipped))} are no verdict, left out[/yellow]",
            soft_wrap=True,
        )
    return feedback


def _session_stats(path: Path, harness: str | None) -> SessionStatsRef:
    """What the session log at `path` says the session took, read by the named or else the first
    installed harness that reads it (`SessionStatsReader`); exits 1 when none does."""
    from dopflow.feedback import SessionStatsRef
    from dopflow.harnesses import available_harnesses, harness_session_stats
    from dopflow.jsonl import split_lines
    try:
        lines = split_lines(path.read_text(encoding="utf-8"))
    except OSError as exc:
        err_console.print(f"[red]Error:[/red] cannot read {escape(str(path))}: {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None
    for name in [harness] if harness else available_harnesses():
        read = harness_session_stats(name)
        stats = read(lines) if read is not None else None
        if stats is not None:
            return SessionStatsRef(path=str(path), harness=name, **stats.model_dump(exclude={"model"}))
    which = f"harness {harness}" if harness else "no installed harness"
    err_console.print(f"[red]Error:[/red] {escape(which)} reads {escape(str(path))} as a session log", soft_wrap=True)
    raise typer.Exit(code=1)


@app.command("feedback")
def feedback_command(
    ref: Annotated[str, typer.Argument(metavar="RUN_OR_TASK", help="A run id, or a task id (its latest run)")],
    outcome: Annotated[Outcome, typer.Option("--outcome", help="ok, defect, rework or reverted")],
    task: Annotated[
        str | None, typer.Option("--task", help="The task of a run of several tasks; on a wave run, its unit run's task")
    ] = None,
    cause: Annotated[str | None, typer.Option("--cause", help="Cause tag, such as spec, agent or review")] = None,
    defect: Annotated[str | None, typer.Option("--defect", help="The defect's short id; required with --outcome defect")] = None,
    found_by: Annotated[str | None, typer.Option("--found-by", help="Who found it first")] = None,
    seen: Annotated[
        list[str] | None,
        typer.Option("--seen-by", help="A finding that had named it: <finding id> or <run id>:<finding id> (repeatable)"),
    ] = None,
    should_have_seen: Annotated[
        str | None, typer.Option("--should-have-seen", help="The node that should have caught it")
    ] = None,
    human_minutes: Annotated[float | None, typer.Option("--human-minutes", min=0)] = None,
    rework_cost: Annotated[float | None, typer.Option("--rework-cost", min=0, help="Measured rework cost in USD")] = None,
    rework_cost_estimated: Annotated[
        float | None, typer.Option("--rework-cost-estimated", min=0, help="Estimated rework cost in USD")
    ] = None,
    rework_tokens: Annotated[int | None, typer.Option("--rework-tokens", min=0)] = None,
    from_session: Annotated[
        Path | None,
        typer.Option("--from-session", help="Session log of the rework: read its duration, tokens and cost once"),
    ] = None,
    harness: Annotated[str | None, typer.Option("--harness", help="Harness whose log --from-session reads", autocompletion=completion.harnesses)] = None,
    fix_commits: Annotated[list[str] | None, typer.Option("--fix-commit", help="A commit that fixed it (repeatable)")] = None,
    follow_up_task: Annotated[str | None, typer.Option("--follow-up-task")] = None,
    note: Annotated[str | None, typer.Option("--note")] = None,
    feedback_file: Annotated[
        Path | None,
        typer.Option(
            "--feedback",
            help="Feedback file to append to (default: $DOP_FEEDBACK, else paths.feedback of the policy)",
        ),
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repository whose paths.feedback is the default file")] = Path("."),
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml (read for paths.feedback)")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the line written as JSON")] = False,
) -> None:
    """Record a human verdict on a task's run in the feedback file, after the run ended.

    Appends one versioned line to the feedback file, which the first write creates. A later line
    for the same task and defect replaces the earlier one when read. A value left out is null,
    never 0. `--seen-by` looks the finding up in the run's journal. `--from-session` reads the
    rework session's log once through its harness; its measured cost and tokens fill
    `rework_cost_usd` and `rework_tokens` unless given. The actor is read from git config only when
    the run journaled one. An unknown run, task or finding exits 1.
    """
    from dopflow.actor import ActorMissing, git_actor
    from dopflow.feedback import (
        FeedbackError,
        FeedbackLine,
        append_feedback,
        resolve_target,
        seen_by,
    )
    from dopflow.feedback import (
        now_iso as feedback_now,
    )
    runs_dir = _default_runs_dir(runs_dir)
    if outcome == "defect" and not defect:
        err_console.print("[red]Error:[/red] --outcome defect needs --defect <id>")
        raise typer.Exit(code=2)
    try:
        target = resolve_target(runs_dir, ref, task)
        seen_by_list = [seen_by(runs_dir, target, s) for s in seen or []]
    except FeedbackError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None
    session = _session_stats(from_session, harness) if from_session is not None else None
    actor = None
    if target.actor_journaled:
        try:
            actor = git_actor(Path.cwd())
        except ActorMissing as exc:
            err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
            raise typer.Exit(code=1) from None
    line = FeedbackLine(
        ts=feedback_now(),
        run_id=target.run_id,
        task_id=target.task_id,
        wave=target.wave,
        outcome=outcome,
        cause=cause,
        defect=defect,
        found_by=found_by,
        seen_by=seen_by_list,
        should_have_seen=should_have_seen,
        human_minutes=human_minutes,
        rework_cost_usd=rework_cost if rework_cost is not None else (session.cost_usd if session else None),
        rework_cost_usd_estimated=rework_cost_estimated,
        rework_tokens=rework_tokens if rework_tokens is not None else (session.tokens if session else None),
        session=session,
        fix_commits=fix_commits or [],
        follow_up_task=follow_up_task,
        note=note,
        actor=actor,
    )
    path = _feedback_path(feedback_file, repo=repo, policy=policy)
    append_feedback(path, line)
    if as_json:
        typer.echo(line.model_dump_json(exclude_none=True))
        return
    console.print(
        f"feedback recorded · task {target.task_id} · run {target.run_id} · {outcome}"
        f"{f' {defect}' if defect else ''} · {path}",
        markup=False,
        highlight=False,
        soft_wrap=True,
    )


def _require_run_id(option: str, value: str) -> None:
    from dopflow.journal import check_run_id
    try:
        check_run_id(value, option)
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise typer.Exit(code=2) from None


@app.command("compare")
def compare_command(
    experiment: Annotated[
        str | None, typer.Argument(help="Compare only this experiment (default: every experiment)", show_default=False)
    ] = None,
    runs_dir: Annotated[
        list[Path] | None,
        typer.Option("--runs-dir", help=RUNS_DIR_HELP + " Repeat it to read several; a run found in two counts once."),
    ] = None,
    after: Annotated[
        str | None, typer.Option("--after", help="Only runs that started after this run")
    ] = None,
    last: Annotated[int | None, typer.Option("--last", min=1, help="Only the last <n> runs")] = None,
    policy: Annotated[Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml")] = None,
    repo: Annotated[
        Path, typer.Option("--repo", help="Repository root (its expectation files give the marks of --html)")
    ] = Path("."),
    html: Annotated[
        Path | None,
        typer.Option("--html", help="Write the comparison and the trends per wave as one self-contained HTML page"),
    ] = None,
    per: Annotated[
        str | None,
        typer.Option("--per", help="A recorded output to divide each arm's cost by, such as plan.files"),
    ] = None,
    feedback_file: Annotated[
        Path | None,
        typer.Option(
            "--feedback",
            help="Feedback file with human verdicts (default: $DOP_FEEDBACK, else paths.feedback of the policy)",
        ),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the comparison as JSON")] = False,
) -> None:
    """Compare experiment arms across runs, and name the hotspots.

    One sample is one task, counted in the arm of the run that committed it (else its latest run),
    summing only the runs of that task in that arm; a unit run listed with its wave run counts once,
    and a wave run's own steps are no sample. Each arm shows its samples, outcomes,
    cost (measured, estimated and unknown apart), tokens, time, review rounds and, with a feedback
    file, its latest human verdicts. An arm is from policy.yaml or from a workflow's
    `experiment.<name>` output; `ready_to_decide` is true when the policy's `min_samples_per_arm`
    is known and every arm has that many samples. An experiment known to neither exits 1.
    `--runs-dir` can be given more than once; a run found in several counts once. With `--html <file>`
    the comparison and the trends per wave (one point per wave run, one line per arm while an
    experiment runs, the expectation files' start, status and verdict marks on the axis) are written
    to one self-contained page instead of being printed.
    Reads the journals, the policy, the feedback file and the expectation files; writes nothing else.
    """
    from pydantic import ValidationError

    from dopflow.compare import (
        CompareError,
        merge_journals,
        render_compare,
        wave_trends,
    )
    from dopflow.compare import (
        compare as compare_runs,
    )
    from dopflow.compare_html import render_html
    from dopflow.journal import bound_order_key, journal_order_key
    dirs = runs_dir or [_default_runs_dir(None, repo=repo, policy=policy)]
    journals = merge_journals(dirs)
    if after is not None:
        try:
            bound = bound_order_key("--after", after, dirs)
        except ValueError as exc:
            err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
            raise typer.Exit(code=2) from None
        journals = [j for j in journals if journal_order_key(j.run_dir) > bound]
    if last is not None:
        journals = journals[-last:]
    try:
        pol = _load_optional_policy(policy)
    except (OSError, ValueError, ValidationError) as exc:
        err_console.print(f"[red]policy invalid:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None
    feedback = _read_feedback(feedback_file, repo=repo, policy=policy)
    try:
        data = compare_runs(journals, policy=pol, feedback=feedback, experiment=experiment, per=per)
    except CompareError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None
    if html is not None:
        trends = wave_trends(journals, feedback=feedback, per=per, repo=repo, policy_path=_policy_path(policy))
        html.parent.mkdir(parents=True, exist_ok=True)
        html.write_text(render_html(data, trends), encoding="utf-8")
        console.print(f"wrote {html}", markup=False, highlight=False, soft_wrap=True)
        return
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2) if as_json else render_compare(data))


def _expect_text(x: dict[str, Any]) -> str:
    """`node.unit/review.hours per tasks.count [plan=one-agent] down: 1.2 (journal) · bound 1.0 not reached · better`."""
    name = x["metric"] + (f" per {x['per']}" if x.get("per") else "") + (f" [{x['arm']}]" if x.get("arm") else "")
    value = f"{x['value']:.4g} ({x['source']})" if x["value"] is not None else f"not measurable: {x['reason']}"
    parts = [f"{name} {x['direction']}: {value}"]
    if x["reached"] is not None:
        parts.append(f"bound {x['bound']:g} {'reached' if x['reached'] else 'not reached'}")
    if x["trend"] is not None:
        parts.append(f"{x['trend']} {'as' if x['trend'] == 'same' else 'than'} {x['baseline']:g}")
    return " · ".join(parts)


@app.command("expectations")
def expectations_command(
    run_id: Annotated[
        str | None, typer.Argument(help="Wave run id (default: the latest wave run)")
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml (read for paths.runs and paths.expectations)")
    ] = None,
    summary: Annotated[
        Path | None,
        typer.Option("--summary", help="The evaluation collector's JSON: its `summary` gives the collector's metric names"),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
) -> None:
    """List what a wave run has to answer for: the expectations added since the previous wave and every
    one still open (each with its start commit from git and the value of each expected metric for the
    wave), the nodes whose fingerprint changed, and the changed nodes and paths no expectation touches.
    Unannounced changes are listed, never an error."""
    import yaml

    from dopflow.expectations import ExpectationError, resolve_wave
    runs_dir = _default_runs_dir(runs_dir, repo=repo, policy=policy)
    try:
        collected = None
        if summary is not None:
            data = json.loads(summary.read_text(encoding="utf-8"))
            collected = data.get("summary", data) if isinstance(data, dict) else None
        result = resolve_wave(repo, runs_dir, run_id, policy_path=_policy_path(policy), summary=collected)
    except (ExpectationError, ValueError, TypeError, OSError, yaml.YAMLError) as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    rng = f"{result['previous_base_commit'][:9]}..{result['base_commit'][:9]}" if result["previous_base_commit"] else f"up to {result['base_commit'][:9]}"
    console.print(f"{result['run']} · {result['workflow']} · {rng}", markup=False, highlight=False, soft_wrap=True)
    for title, key in (("added in range", "added"), ("still open", "open")):
        console.print(f"{title}: {len(result[key])}", markup=False, highlight=False)
        for e in result[key]:
            due = " · review due" if e["due"] else ""
            console.print(
                f"  {e['id']} {e['status']} · start {e['start_commit'][:9]} · {len(e['verdicts'])}/{e['review_after']} waves{due}",
                markup=False,
                highlight=False,
                soft_wrap=True,
            )
            if key == "open":
                for x in e["expects"]:
                    console.print(f"    {_expect_text(x)}", markup=False, highlight=False, soft_wrap=True)
    if result["uncommitted"]:
        console.print(f"not committed yet: {', '.join(result['uncommitted'])}", markup=False, highlight=False, soft_wrap=True)
    for node in result["changed_nodes"]:
        console.print(f"node {node['change']}: {node['node']}", markup=False, highlight=False, soft_wrap=True)
    for node in result["unannounced"]["nodes"]:
        console.print(f"unannounced node: {node}", markup=False, highlight=False, soft_wrap=True)
    for path in result["unannounced"]["paths"]:
        console.print(f"unannounced path: {path}", markup=False, highlight=False, soft_wrap=True)
    for p in result["invalid"]:
        err_console.print(f"[yellow]invalid expectation:[/yellow] {escape(p['file'])}: {escape(p['field'])}: {escape(p['message'])}", soft_wrap=True)


@app.command("skill-audit")
def skill_audit_command(
    record: Annotated[
        str | None, typer.Option("--record", help="Write the check file <date>-<label>.md in paths.audit_checks with the numbers")
    ] = None,
    metric: Annotated[
        list[str] | None,
        typer.Option("--metric", help="NAME=ARG: a figure a plugin registers under dopflow.metrics (repeatable)"),
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repository root")] = Path("."),
    policy: Annotated[
        Path | None, typer.Option("--policy", "-p", help="Path to policy.yaml (paths.audit, paths.audit_checks, audit)")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON")] = False,
) -> None:
    """Sum the skill audit rows no check has read yet per skill and category, carrying open clusters of
    older rows along. `--record LABEL` writes the check file whose `Read:` line the next check skips.
    The audit CSVs are read from paths.audit; `audit:` of the policy renames skills and exempts categories
    from the clusters. Writes nothing without `--record`."""
    import yaml

    from dopflow.paths import read_audit, resolve_audit_checks_dir, resolve_audit_dir
    from dopflow.skill_audit import (
        SkillAuditError,
        evaluate_metrics,
        record_check,
        render,
        skill_audit,
    )
    policy_file = _policy_path(policy)
    try:
        spec = read_audit(policy_file)
        audit_dir = resolve_audit_dir(repo, policy_file)
        checks_dir = resolve_audit_checks_dir(repo, policy_file)
        if not audit_dir.is_dir():
            raise SkillAuditError(f"no audit directory at {audit_dir}")
        csv_files = [(f.name, f.read_text(encoding="utf-8")) for f in sorted(audit_dir.glob("*.csv"))]
        check_texts = [f.read_text(encoding="utf-8") for f in sorted(checks_dir.glob("*.md"))] if checks_dir.is_dir() else []
        result = skill_audit(csv_files, check_texts, spec)
        metrics = evaluate_metrics(repo.resolve(), metric or [])
        check = record_check(checks_dir, record, render(result, title=f"Audit {record}", metrics=metrics)) if record else None
    except (SkillAuditError, ValueError, TypeError, yaml.YAMLError) as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None
    if as_json:
        typer.echo(json.dumps({**result, "metrics": metrics, "check_file": str(check) if check else None}, ensure_ascii=False, indent=2))
        return
    console.print(escape(render(result, title=f"Audit {record}" if record else "Audit since the last check", metrics=metrics)), highlight=False, soft_wrap=True)
    if check:
        console.print(f"check file {escape(str(check))}", highlight=False, soft_wrap=True)


@app.command("report")
def report_command(
    run_ids: Annotated[
        list[str] | None, typer.Argument(help="Run ids (default: the latest run)", show_default=False, autocompletion=completion.run_ids)
    ] = None,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="Every run that started at or after this run (by its start time; an id without its "
            "run directory names only its minute)",
            autocompletion=completion.run_ids,
        ),
    ] = None,
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repo searched for the run's commit")] = Path("."),
    as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON")] = False,
    feedback_file: Annotated[
        Path | None,
        typer.Option(
            "--feedback",
            help="Feedback file with human verdicts (default: $DOP_FEEDBACK, else paths.feedback of the policy)",
        ),
    ] = None,
) -> None:
    """Summarize runs: outcome, cost, tokens, time, review rounds, loop state, criteria and commit.

    One run id (or none: the latest run) prints one block; `--json` prints that run's report as a flat
    object `{run_id, workflow, outcome, …, tasks}`. Several run ids or `--since` print one block per
    run and a total row; `--json` prints `{runs: [<flat report>, …], total}`, also when `--since`
    matches one run. A run id given twice counts once.
    When the feedback file exists, each task shows its current human verdicts and the report the
    escaped defect rate, human rework and true cost per clean task.
    Reads the runs' journals, the feedback file and `git log`; writes nothing.
    """
    from dopflow.journal import EventJournal, find_latest_run, journal_order_key, list_run_journals
    from dopflow.report import build_report, build_reports, render_report, render_reports
    runs_dir = _default_runs_dir(runs_dir, repo=repo)
    feedback = _read_feedback(feedback_file, repo=repo)
    if since is not None and run_ids:
        err_console.print("[red]Error:[/red] pass run ids or --since, not both")
        raise typer.Exit(code=2)
    if since is not None:
        _require_run_id("--since", since)
        # an id whose directory holds no journal names only its minute: every run of that minute
        since_key = journal_order_key(runs_dir / since)
        journals = [j for j in list_run_journals(runs_dir) if journal_order_key(j.run_dir) >= since_key]
        if not journals:
            err_console.print(f"[yellow]no run at or after {escape(since)} in[/yellow] {escape(str(runs_dir))}")
            raise typer.Exit(code=1)
    elif run_ids:
        journals = []
        for run_id in dict.fromkeys(run_ids):
            run_dir = runs_dir / run_id
            if not (run_dir / "events.jsonl").is_file():
                err_console.print(f"[yellow]no run {escape(run_id)} in[/yellow] {escape(str(runs_dir))}")
                raise typer.Exit(code=1)
            journals.append(EventJournal(run_dir))
    else:
        latest = find_latest_run(runs_dir)
        if latest is None:
            err_console.print(f"[yellow]no run found in[/yellow] {escape(str(runs_dir))}")
            raise typer.Exit(code=1)
        journals = [latest]
    if since is None and len(journals) == 1:
        data = build_report(journals[0], repo=repo, feedback=feedback)
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2) if as_json else render_report(data))
        return
    many = build_reports(journals, repo=repo, feedback=feedback)
    typer.echo(json.dumps(many, ensure_ascii=False, indent=2) if as_json else render_reports(many))


SessionRef = Annotated[
    str, typer.Argument(metavar="SESSION", help="A session as `dop session list` names it: <run>/<task>/<node>#<attempt>")
]
SessionRunsDir = Annotated[Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)]


@contextlib.contextmanager
def _session_errors() -> Iterator[None]:
    from dopflow.session_view import SessionNotFound
    try:
        yield
    except SessionNotFound as exc:
        err_console.print(str(exc), markup=False, highlight=False, soft_wrap=True)
        raise typer.Exit(code=1) from None


@session_app.command("list")
def session_list(
    run_id: Annotated[
        str | None, typer.Argument(help="A run, or a wave with its unit runs (default: the last ones)", show_default=False)
    ] = None,
    last: Annotated[
        int, typer.Option("--last", min=1, help="Without a run id: how many waves and runs of their own to go back")
    ] = DEFAULT_LAST,
    runs_dir: SessionRunsDir = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the sessions as JSON")] = False,
) -> None:
    """List the agent sessions of the last waves and runs, one row per session start.

    The newest wave or run comes first; within it, each run's sessions follow in the order they
    started. An exec node has no session and no row. `--json` prints `{sessions: [...]}`. Reads the
    runs' journals; writes nothing.
    """
    from dopflow.session_view import list_sessions
    runs_dir = _default_runs_dir(runs_dir)
    with _session_errors():
        sessions = list_sessions(runs_dir, run_id, last=last)
    if as_json:
        typer.echo(json.dumps({"sessions": [s.row() for s in sessions]}, ensure_ascii=False, indent=2))
        return
    if not sessions:
        err_console.print(f"[yellow]no session found in[/yellow] {escape(str(runs_dir))}")
        raise typer.Exit(code=1)
    rows = [(s.ref, s.runner, s.context, s.result, s.duration or "—") for s in sessions]
    rows.insert(0, ("session", "runner", "context", "result", "time"))
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    for row in rows:
        typer.echo("  ".join([*(cell.ljust(w) for cell, w in zip(row, widths, strict=False)), row[4]]))


@session_app.command("prompt")
def session_prompt(
    ref: SessionRef,
    raw: Annotated[bool, typer.Option("--raw", help="Print the prompt file unchanged, without a header")] = False,
    runs_dir: SessionRunsDir = None,
) -> None:
    """Print the prompt dopflow handed to a session, as Markdown that keeps its line breaks.

    A line of JSON prints indented over several lines. The prompt is dopflow's part alone: what the
    harness adds by itself (its system prompt, CLAUDE.md, skills, hooks) and the earlier turns of a
    resumed session are not in it. Reads the run directory; writes nothing.
    """
    from dopflow.session_view import find_session, render_prompt
    runs_dir = _default_runs_dir(runs_dir)
    with _session_errors():
        session = find_session(runs_dir, ref)
        typer.echo(session.prompt_text() if raw else render_prompt(session), nl=False)


@session_app.command("diff")
def session_diff(ref: SessionRef, runs_dir: SessionRunsDir = None) -> None:
    """Print what changed in a session's prompt since the node's previous session in the same run,
    such as the review findings a second attempt gets. Reads the run directory; writes nothing."""
    from dopflow.session_view import find_session, render_diff
    runs_dir = _default_runs_dir(runs_dir)
    with _session_errors():
        session = find_session(runs_dir, ref)
        before: SessionStart | None = find_session(runs_dir, session.previous) if session.previous else None
        typer.echo(render_diff(session, before), nl=False)


@session_app.command("said")
def session_said(
    ref: Annotated[str, typer.Argument(help="A run, for all its sessions, or one session", show_default=False)],
    newest_first: Annotated[bool, typer.Option("--newest-first", help="Begin with what was said last")] = False,
    runs_dir: SessionRunsDir = None,
) -> None:
    """Print only what the agents wrote to be read, as Markdown: their steps in between and their
    closing words, without tool calls and output. A heading names each session with its duration, cost,
    model and result; below it stand its summary and the command that prints the session with its tool
    calls. The id of a wave gives its own steps.

    Prints what the logs hold now. Reads the run directory; writes nothing.
    """
    from dopflow.harnesses import harness_log_reader
    from dopflow.session_view import find_session, list_sessions, render_said
    runs_dir = _default_runs_dir(runs_dir)
    with _session_errors():
        sessions = (
            [find_session(runs_dir, ref)]
            if "/" in ref
            else [s for s in list_sessions(runs_dir, ref) if s.run_id == ref]
        )
        typer.echo(render_said(sessions, harness_log_reader, newest_first=newest_first), nl=False)


@session_app.command("log")
def session_log(
    ref: SessionRef,
    full: Annotated[bool, typer.Option("--full", help="Print each tool's whole output")] = False,
    runs_dir: SessionRunsDir = None,
) -> None:
    """Print what a session did, as Markdown: assistant text, tool calls and their shortened output.

    The harness the node ran on reads its own log; one that cannot shows the raw lines. Session
    starts that wrote to the same log (a retry of one attempt) print together. Prints what the log
    holds now; `dop tail` follows a running session. Reads the run directory; writes nothing.
    """
    from dopflow.harnesses import harness_log_reader
    from dopflow.session_view import find_session, render_log
    runs_dir = _default_runs_dir(runs_dir)
    with _session_errors():
        session = find_session(runs_dir, ref)
        typer.echo(render_log(session, harness_log_reader(session.harness), full=full), nl=False)


@session_app.command("outline")
def session_outline(
    run_id: Annotated[str, typer.Argument(help="A run; a wave run shows its own steps and names its unit runs")],
    runs_dir: SessionRunsDir = None,
) -> None:
    """Print every attempt of a run as one JSON document for a yard-tui `show = "outline"` window.

    One section per attempt in journal order, agent and exec steps alike, with the entries Input
    (the prompt as sent, or the command; from the second attempt on what changed stands first),
    Session (the log, tool output shortened as `dop session log` does) and Output (declared outputs,
    findings, exit code and error). `live` is true while a process runs the run. Reads the run
    directory; writes nothing.
    """
    from dopflow.session_outline import build_outline

    runs_dir = _default_runs_dir(runs_dir)
    with _session_errors():
        document = build_outline(runs_dir, run_id)
    typer.echo(json.dumps(document, ensure_ascii=False, indent=2))


@app.command("audit")
def audit_command(
    rev: Annotated[
        str,
        typer.Argument(
            help="The commit (a sha or any git revision), a range `a..b`, or a node attempt "
            "`<run>/<task>/<node>#<attempt>`"
        ),
    ],
    runs_dir: Annotated[
        Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)
    ] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repo the commit is in")] = Path("."),
    as_json: Annotated[bool, typer.Option("--json", help="Print the audit as JSON")] = False,
    feedback_file: Annotated[
        Path | None,
        typer.Option(
            "--feedback",
            help="Feedback file with human verdicts (default: $DOP_FEEDBACK, else paths.feedback of the policy)",
        ),
    ] = None,
) -> None:
    """Show the run that made a commit: its report for the commit's task and that task's journal.

    A range `a..b` (as `git log` reads it, merge commits included) gives the evidence of every commit
    in it, oldest first, such as `v1.1..v1.2`: run, task, task meta, run configuration, gate and review
    results, and journaled configuration changes and acceptances, as Markdown. `--json` prints an array
    with one object per commit: the keys of a single commit plus `subject`, or `{commit, subject,
    reason}` for a commit whose run journal is not found, which does not change the exit code.
    An empty range exits 0; `a...b` is refused.

    The task and run come from the commit's `Dopflow:` trailer, `Dopflow: <task id> | <run id> | …`.
    A commit without it is looked up in the journals: the oldest run with a node that moved
    the lane's HEAD (commit, rebase) or the base HEAD (merge) to it. Run journals stay on the machine that ran
    them; a run not under `--runs-dir` exits with code 1. A commit of a unit run also names the wave
    run it belongs to. `--json` prints `{commit, run_id, wave_run, task, found_by, report, events}`.
    When the feedback file exists, the report shows the task's current human verdicts.
    Reads `git log`, the runs directory and the feedback file; writes nothing.

    An attempt reference (`dop session list` and the board comments print them) prints that attempt's
    full declared outputs from the run's journal instead, for a parked or failed run without a commit
    too; `--json` prints `{ref, run_id, task, node, attempt, outcome, error, outputs}`. It needs
    only the runs directory, not the worktree the run started from.
    """
    from dopflow.audit import (
        AuditError,
        attempt_audit,
        build_audit,
        build_range_audit,
        find_audit_target,
        is_range,
        parse_attempt_ref,
        render_attempt_audit,
        render_audit,
        render_range_audit,
    )
    runs_dir = _default_runs_dir(runs_dir, repo=repo)
    attempt = parse_attempt_ref(rev)
    if attempt is not None:
        try:
            shown = attempt_audit(attempt, runs_dir)
        except AuditError as exc:
            err_console.print(f"[yellow]{escape(str(exc))}[/yellow]", soft_wrap=True)
            raise typer.Exit(code=1) from None
        typer.echo(json.dumps(shown, ensure_ascii=False, indent=2) if as_json else render_attempt_audit(shown))
        return
    try:
        if is_range(repo, rev):
            audits = build_range_audit(
                repo, rev, runs_dir=runs_dir, feedback=_read_feedback(feedback_file, repo=repo)
            )
            typer.echo(
                json.dumps(audits, ensure_ascii=False, indent=2) if as_json else render_range_audit(rev, audits)
            )
            return
        target = find_audit_target(repo, rev, runs_dir)
    except AuditError as exc:
        err_console.print(f"[yellow]{escape(str(exc))}[/yellow]", soft_wrap=True)
        raise typer.Exit(code=1) from None
    data = build_audit(target, runs_dir=runs_dir, repo=repo, feedback=_read_feedback(feedback_file, repo=repo))
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2) if as_json else render_audit(data, runs_dir=runs_dir))


@findings_app.command("collect")
def findings_collect_command(
    run_ids: Annotated[
        list[str] | None,
        typer.Argument(help="Optional run IDs to scan (default: all runs under --runs-dir)", show_default=False),
    ] = None,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="Only scan runs started at or after this run ID or ISO-8601 timestamp",
        ),
    ] = None,
    runs_dir: Annotated[Path | None, typer.Option("--runs-dir", help=RUNS_DIR_HELP)] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help=f"Target triage JSONL file (default: ${FINDINGS_ENV}, else paths.findings of the policy)",
        ),
    ] = None,
    severity: Annotated[
        str,
        typer.Option("--severity", help="Comma-separated severities to collect, or 'all'"),
    ] = "low",
    node: Annotated[
        list[str] | None,
        typer.Option("--node", help="Filter to specific review node name(s); repeatable"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Report what would be added or merged without writing"),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print the summary as JSON"),
    ] = False,
    repo: Annotated[
        Path,
        typer.Option("--repo", help="Repository whose policy paths are used as defaults"),
    ] = Path("."),
    policy: Annotated[
        Path | None,
        typer.Option("--policy", "-p", help="Path to policy.yaml (read for paths.runs and paths.findings)"),
    ] = None,
) -> None:
    """Collect residual findings from dopflow run journals into an idempotent triage JSONL file.

    Reads `events.jsonl` directly (including interrupted runs), preserves existing triage state on
    every re-sync, and writes atomically via temp file + fsync + rename.
    """
    from dopflow.findings_store import collect_into_file, parse_severities
    target_runs = _default_runs_dir(runs_dir, repo=repo, policy=policy)
    target_output = _findings_path(output, repo=repo, policy=policy)
    severities = parse_severities(severity)
    nodes = set(node) if node else None
    try:
        result = collect_into_file(
            target_runs,
            target_output,
            run_ids=run_ids,
            since=since,
            severities=severities,
            nodes=nodes,
            dry_run=dry_run,
        )
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=2) from None
    except FileNotFoundError as exc:
        err_console.print(f"[yellow]{escape(str(exc))}[/yellow]", soft_wrap=True)
        raise typer.Exit(code=1) from None
    except (OSError, json.JSONDecodeError) as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None

    for warning in result.warnings:
        err_console.print(f"[yellow]warning:[/yellow] {escape(warning)}", soft_wrap=True)
    if as_json:
        typer.echo(result.model_dump_json(indent=2))
        return
    mode = " (dry-run)" if result.dry_run else ""
    typer.echo(
        f"findings collect{mode}: scanned {result.runs_scanned} run(s) -> "
        f"+{result.added} new, {result.merged} merged, {result.updated} updated, "
        f"{result.existing} existing, "
        f"{result.total} total ({result.output})"
    )


@findings_app.command("list")
def findings_list_command(
    path: Annotated[
        Path | None,
        typer.Argument(
            help=f"Findings JSONL file (default: ${FINDINGS_ENV}, else paths.findings of the policy)",
            show_default=False,
        ),
    ] = None,
    status_filter: Annotated[
        str,
        typer.Option("--filter", help=f"Status filter: {', '.join(STATUS_FILTERS)} (open = new + skipped)"),
    ] = "open",
    search: Annotated[
        str,
        typer.Option("--search", help="Case-insensitive substring search across ID, file, body, task, node"),
    ] = "",
    severity: Annotated[
        str | None,
        typer.Option("--severity", help="Comma-separated severities to include, or 'all'"),
    ] = None,
    node: Annotated[
        list[str] | None,
        typer.Option("--node", help="Filter to specific review node name(s); repeatable"),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", min=0, help="Maximum rows to show (0 = all)"),
    ] = 0,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print matching records as a JSON array"),
    ] = False,
    repo: Annotated[
        Path,
        typer.Option("--repo", help="Repository whose paths.findings is the default file"),
    ] = Path("."),
    policy: Annotated[
        Path | None,
        typer.Option("--policy", "-p", help="Path to policy.yaml (read for paths.findings)"),
    ] = None,
) -> None:
    """List findings from the triage JSONL file as a table or JSON."""
    from dopflow.findings_store import load_findings, parse_severities
    from dopflow.findings_view import filter_records, render_table
    if status_filter not in STATUS_FILTERS:
        err_console.print(
            f"[red]Error:[/red] --filter must be one of: {', '.join(STATUS_FILTERS)}",
            soft_wrap=True,
        )
        raise typer.Exit(code=2)
    target = _findings_path(path, repo=repo, policy=policy)
    if not target.is_file():
        err_console.print(f"[yellow]findings file not found:[/yellow] {escape(str(target))}", soft_wrap=True)
        raise typer.Exit(code=1)
    try:
        records = load_findings(target)
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None

    severities = parse_severities(severity)
    nodes = set(node) if node else None
    if as_json:
        filtered = filter_records(
            records,
            status_filter=status_filter,
            query=search,
            severities=severities,
            nodes=nodes,
        )
        rows = filtered[:limit] if limit > 0 else filtered
        typer.echo(json.dumps([r.model_dump() for r in rows], ensure_ascii=False, indent=2))
        return
    render_table(
        records,
        status_filter=status_filter,
        query=search,
        severities=severities,
        nodes=nodes,
        limit=limit,
        console=console,
    )


@findings_app.command("mark")
def findings_mark_command(
    finding_id: Annotated[
        str,
        typer.Argument(help="Finding ID (e.g. f_9a1c3e2b) or full dedup_key"),
    ],
    status: Annotated[
        TriageStatus,
        typer.Option("--status", "-s", help="New triage status: new, skipped, task, or rejected"),
    ],
    task: Annotated[
        str | None,
        typer.Option("--task", help="Linked task ID (required when --status task)"),
    ] = None,
    reason: Annotated[
        str | None,
        typer.Option("--reason", help="Optional triage note or rejection reason"),
    ] = None,
    file: Annotated[
        Path | None,
        typer.Option(
            "--file",
            "-f",
            help=f"Findings JSONL file (default: ${FINDINGS_ENV}, else paths.findings of the policy)",
        ),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print the updated finding record as JSON"),
    ] = False,
    repo: Annotated[
        Path,
        typer.Option("--repo", help="Repository whose paths.findings is the default file"),
    ] = Path("."),
    policy: Annotated[
        Path | None,
        typer.Option("--policy", "-p", help="Path to policy.yaml (read for paths.findings)"),
    ] = None,
) -> None:
    """Update the triage status of one finding atomically."""
    from dopflow.findings_store import update_triage_atomic
    target = _findings_path(file, repo=repo, policy=policy)
    try:
        _, updated = update_triage_atomic(target, finding_id, status=status, task=task, reason=reason)
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=2) from None
    except (FileNotFoundError, KeyError) as exc:
        err_console.print(f"[yellow]{escape(str(exc))}[/yellow]", soft_wrap=True)
        raise typer.Exit(code=1) from None
    if as_json:
        typer.echo(updated.model_dump_json(indent=2))
        return
    extra = f" ({updated.triage.task})" if updated.triage.task else ""
    typer.echo(f"{updated.id} -> {updated.triage.status}{extra}")


@findings_app.command("view")
def findings_view_command(
    path: Annotated[
        Path | None,
        typer.Argument(
            help=f"Findings JSONL file (default: ${FINDINGS_ENV}, else paths.findings of the policy)",
            show_default=False,
        ),
    ] = None,
    status_filter: Annotated[
        str,
        typer.Option("--filter", help=f"Initial status filter: {', '.join(STATUS_FILTERS)} (open = new + skipped)"),
    ] = "open",
    search: Annotated[
        str,
        typer.Option("--search", help="Initial search query"),
    ] = "",
    dump: Annotated[
        bool,
        typer.Option("--dump", help="Print a static table and exit instead of launching the interactive TUI"),
    ] = False,
    limit: Annotated[
        int,
        typer.Option("--limit", min=0, help="Row limit for --dump / non-TTY output (0 = all)"),
    ] = 20,
    repo: Annotated[
        Path,
        typer.Option("--repo", help="Repository whose paths.findings is the default file"),
    ] = Path("."),
    policy: Annotated[
        Path | None,
        typer.Option("--policy", "-p", help="Path to policy.yaml (read for paths.findings)"),
    ] = None,
) -> None:
    """Open an interactive terminal table viewer to browse and triage collected findings.

    Falls back to a static table when `--dump` is set, stdout/stdin is not a TTY, or curses is
    unavailable. Press `?` inside the viewer for keybindings.
    """
    from dopflow.findings_store import load_findings
    from dopflow.findings_view import curses_available, render_table, run_view_tui
    from dopflow.terminal import attached_terminal
    if status_filter not in STATUS_FILTERS:
        err_console.print(
            f"[red]Error:[/red] --filter must be one of: {', '.join(STATUS_FILTERS)}",
            soft_wrap=True,
        )
        raise typer.Exit(code=2)
    target = _findings_path(path, repo=repo, policy=policy)
    if not target.is_file():
        err_console.print(f"[yellow]findings file not found:[/yellow] {escape(str(target))}", soft_wrap=True)
        raise typer.Exit(code=1)
    try:
        records = load_findings(target)
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {escape(str(exc))}", soft_wrap=True)
        raise typer.Exit(code=1) from None

    interactive = attached_terminal()
    if dump or not interactive or not curses_available():
        if not dump and interactive and not curses_available():
            err_console.print(
                "[yellow]curses is unavailable; printing static table instead[/yellow]",
                soft_wrap=True,
            )
        render_table(
            records,
            status_filter=status_filter,
            query=search,
            limit=limit,
            console=console,
        )
        return
    run_view_tui(target, records, initial_filter=status_filter, initial_search=search)


app.command("diff")(diff_command)


def _mount_plugin_commands(target: typer.Typer) -> None:
    """Mount external CLI subcommands registered under the `dop.commands` entry-point group."""
    existing = {cmd.name or (cmd.callback.__name__ if cmd.callback else "") for cmd in target.registered_commands} | {
        grp.name for grp in target.registered_groups if grp.name
    }
    for ep in entry_points(group=DOP_COMMANDS_GROUP):
        if ep.name in existing:
            continue
        try:
            loaded = ep.load()
        except Exception:  # noqa: BLE001, S112 - a broken external command plugin must not break dopflow
            continue
        if isinstance(loaded, typer.Typer):
            if len(loaded.registered_commands) == 1 and not loaded.registered_groups:
                cmd_info = loaded.registered_commands[0]
                if cmd_info.callback is not None:
                    raw_help = cmd_info.help if isinstance(cmd_info.help, str) and cmd_info.help else loaded.info.help
                    cmd_help = raw_help if isinstance(raw_help, str) and raw_help else None
                    target.command(
                        ep.name,
                        context_settings=cmd_info.context_settings,
                        help=cmd_help,
                    )(cmd_info.callback)
                    existing.add(ep.name)
            else:
                target.add_typer(loaded, name=ep.name)
                existing.add(ep.name)
        elif callable(loaded):
            target.command(ep.name, context_settings={"allow_interspersed_args": False})(loaded)
            existing.add(ep.name)


_mount_plugin_commands(app)
