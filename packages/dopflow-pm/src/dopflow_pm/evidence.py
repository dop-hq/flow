"""Class A evidence reader, briefing formatter, and explicit `Go` command gate.

The PM agent reads Class A evidence only (`dop status`, the journal events and report data
`dopflow.plugin` reads, and redacted `exec` log tails) and never opens Class C runner session logs
(`logs/*.jsonl`). State-changing `dop` commands and board writes require explicit operator `Go`.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dopflow.plugin import (
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    read_events,
    read_report,
    read_workflow,
)
from dopflow_pm.redact import redact, redact_field
from dopflow_pm.runs import (
    RunSummary,
    Scheduling,
    dop_command,
    latest_runs,
    node_events,
    summarize_run,
)
from dopflow_pm.spool import atomic_write, locked


class ClassAViolationError(PermissionError):
    """Raised when code attempts to read a Class C runner session log (`logs/*.jsonl`)."""


class ApprovalRequiredError(PermissionError):
    """Raised when a state-changing command is invoked without explicit operator `Go`."""


class UnknownProposalError(KeyError):
    """Raised when a `Go` names no pending proposal."""


_READ_ONLY_DOP_SUBCOMMANDS = frozenset({"status", "report", "audit", "plan", "validate", "diagram"})
_GO_RE = re.compile(
    r"(?:<@(?P<mention>[A-Z0-9]+)(?:\|[^>]*)?>\s*)?(?i:go)\s+(?P<proposal_id>[A-Za-z0-9._-]*[A-Za-z0-9_-])[.!]*"
)


def assert_class_a_path(path: Path) -> Path:
    """Verify `path` is not a Class C runner session log (`logs/*.jsonl`)."""
    resolved = path.expanduser()
    parts = resolved.parts
    if "logs" in parts and resolved.suffix == ".jsonl":
        raise ClassAViolationError(
            f"Refusing to open Class C runner session log: {path} (ADR-0001 P1, ADR-0007, ADR-0009)"
        )
    return resolved


def redact_exec_text(text: str, *, max_lines: int = 25) -> str:
    """Return a redacted tail of an `exec` log suitable for Class A briefings."""
    return "\n".join(redact(text).splitlines()[-max_lines:])


def is_read_only_command(argv: list[str]) -> bool:
    """Return `True` only for explicitly allow-listed read-only `dop` commands."""
    if len(argv) >= 2 and argv[0] == "dop":
        return argv[1] in _READ_ONLY_DOP_SUBCOMMANDS
    return False


def parse_go(reply: str, *, bot_user_id: str | None = None) -> str | None:
    """Return the proposal ID an operator reply approves, or `None` if it approves nothing.

    The whole reply is `Go <proposal_id>`, optionally preceded by a mention of the bot
    (`bot_user_id`) and followed by `.` or `!`.
    """
    match = _GO_RE.fullmatch(reply.strip())
    if match is None or match["mention"] not in (None, bot_user_id):
        return None
    return match["proposal_id"]


@dataclass(frozen=True)
class EvidenceCitation:
    """Structured Class A citation backing an escalation or wave briefing."""

    run_id: str
    task_id: str | None = None
    node: str | None = None
    status: str = "unknown"
    exit_code: int | None = None
    findings: list[str] = field(default_factory=list)
    park_reason: str | None = None  # what `task.park` asks a person
    waiting: str | None = None  # why an unfinished run stopped
    resets_at: int | None = None  # the account reset it waits for, epoch seconds
    end_kind: str | None = None
    error: str | None = None
    exec_tail: str | None = None
    last_event_ts: str | None = None


@dataclass(frozen=True)
class ProposedAction:
    """A state-changing command proposed to the operator awaiting explicit `Go`."""

    proposal_id: str
    label: str
    argv: list[str]
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def command_text(self) -> str:
        """Shell-formatted command preview shown to the operator."""
        return shlex.join(self.argv)


def _findings_of(events: list[Any]) -> list[str]:
    """The findings the latest attempt of each node delivered, one line each."""
    latest: dict[tuple[str, str | None, str], list[Any]] = {}
    for event in events:
        if isinstance(event, NodeCompletedEvent | NodeFailedEvent):
            for key, value in event.outputs.items():
                if key.endswith(".findings") and isinstance(value, list):
                    latest[(event.node_id, event.task_id, key)] = value
    lines: list[str] = []
    for found in latest.values():
        for item in found:
            if not isinstance(item, dict):
                continue
            where = str(item.get("file") or "")
            if where and item.get("line") is not None:
                where += f":{item['line']}"
            head = f"[{item.get('severity', 'medium')}] {where}".strip()
            lines.append(f"{head} {item.get('body') or ''}".strip())
    return lines


def _exec_tail(run_dir: Path, started: NodeStartedEvent | None) -> str | None:
    """The redacted tail of the log of the `exec` attempt `started`."""
    if started is None or started.node_type != "exec" or not started.log_path:
        return None
    path = assert_class_a_path(run_dir / "logs" / Path(started.log_path).name)
    if path.suffix != ".log" or not path.is_file():
        return None
    return redact_exec_text(path.read_text(encoding="utf-8", errors="replace"))


def collect_run_evidence(
    runs_dir: Path,
    run_id: str,
    *,
    report: Mapping[str, Any] | None = None,
) -> EvidenceCitation:
    """Extract Class A evidence (node, exit code, findings, park reason) for one run from its
    journal events and its report; `report` is the report a notifier event carries.

    Raises:
        LookupError: `run_id` names no run under `runs_dir`.
    """
    events = read_events(runs_dir, run_id)
    data = report if report else read_report(runs_dir, run_id)
    summary = summarize_run(run_id, events)
    nodes = node_events(events)
    last = nodes[-1] if nodes else None
    end = None if isinstance(last, NodeStartedEvent) else last
    started = next(
        (
            e
            for e in reversed(nodes)
            if isinstance(e, NodeStartedEvent)
            and last is not None
            and (e.node_id, e.task_id) == (last.node_id, last.task_id)
        ),
        None,
    )
    failed = last if isinstance(last, NodeFailedEvent) else None

    tasks = [t for t in data.get("tasks") or [] if isinstance(t, dict)]
    parks = list(dict.fromkeys(str(t["park"]["reason"]) for t in tasks if t.get("park")))
    task_id = summary.task_id
    if task_id is None and not summary.is_wave and tasks and tasks[0].get("task"):
        task_id = str(tasks[0]["task"])
    error = failed.error if failed is not None else data.get("error")

    return EvidenceCitation(
        run_id=run_id,
        task_id=task_id,
        node=last.node_id if last is not None else None,
        status=str(data.get("outcome") or summary.state),
        exit_code=end.exit_code if end is not None else None,
        findings=_findings_of(events),
        park_reason="; ".join(parks) or None,
        waiting=summary.waiting,
        resets_at=summary.resets_at,
        end_kind=failed.end_kind if failed is not None else None,
        error=str(error) if error else None,
        exec_tail=_exec_tail(runs_dir / run_id, started),
        last_event_ts=summary.last_event_ts,
    )


_TRANSIENT_RE = re.compile(
    r"(?i)\b(?:quota|rate[ _-]?limit(?:ed|s)?|usage limit|session limit|account limit|timeout"
    r"|timed out|connection (?:refused|reset|closed|error)|50[234])\b"
)


def classify_stop_bucket(citation: EvidenceCitation) -> str:
    """Classify a run stop into `product decision`, `code/test regression`, or `transient infra/quota`."""
    if citation.status == "parked":
        return "product decision"
    if citation.resets_at or citation.end_kind in {"limit", "connection", "timeout"}:
        return "transient infra/quota"
    if _TRANSIENT_RE.search(citation.error or citation.waiting or ""):
        return "transient infra/quota"
    if citation.park_reason or citation.waiting:
        return "product decision"
    if citation.status == "interrupted":
        return "transient infra/quota"
    return "code/test regression"


def _latest_wave(runs: Mapping[str, RunSummary], state: str, workflow: str | None = None) -> str | None:
    waves = [
        r
        for r in runs.values()
        if r.is_wave and r.state == state and (workflow is None or r.workflow == workflow)
    ]
    return max(waves, key=lambda r: (r.started_at, r.run_id)).run_id if waves else None


def _resume_argv(
    run: RunSummary,
    runs: Mapping[str, RunSummary],
    *,
    scheduling: Scheduling,
    repo: Path,
    runs_dir: Path,
    policy_path: Path | None,
) -> list[str] | None:
    """The `dop resume` command that continues `run`, or None when `dop resume` would refuse or
    pass it over. A unit run of a wave continues with its wave."""
    if scheduling.busy:
        return None
    target = run
    if run.wave_run is not None:
        wave = runs.get(run.wave_run)
        if wave is None or wave.state != "interrupted":
            return None
        target = wave
    if target.is_wave:
        interrupted = _latest_wave(runs, "interrupted")
        if target.state == "interrupted":
            if target.run_id != interrupted:
                return None
        elif interrupted is not None or target.run_id != _latest_wave(runs, "failed", target.workflow):
            return None
    elif target.run_id not in latest_runs(runs):
        return None
    workflow = target.workflow_file
    if workflow is None or not workflow.is_file():
        return None
    try:
        read = read_workflow(workflow)
    except (OSError, ValueError, TypeError):
        return None
    if not read.valid:
        return None
    argv = ["dop", "resume", str(workflow), "--repo", str(repo), "--runs-dir", str(runs_dir)]
    if policy_path is not None:
        argv += ["--policy", str(policy_path.resolve())]
    # a detached scheduler outlives the command; `--detach` takes units of one task only
    if read.board is None or read.board.units_by == "task":
        argv.append("--detach")
    return argv


def propose_actions(
    run_id: str,
    runs: Mapping[str, RunSummary],
    *,
    scheduling: Scheduling,
    repo: Path,
    runs_dir: Path,
    policy_path: Path | None = None,
) -> list[ProposedAction]:
    """The commands that can work on run `run_id` now: `dop resume` and `dop close` for an
    unfinished run or a failed wave run that no live process holds; none for any other run."""
    run = runs.get(run_id)
    if run is None or scheduling.holds(run_id):
        return []
    if not (run.state == "interrupted" or (run.is_wave and run.state == "failed")):
        return []
    proposals: list[ProposedAction] = []
    resume = _resume_argv(
        run,
        runs,
        scheduling=scheduling,
        repo=repo,
        runs_dir=runs_dir,
        policy_path=policy_path,
    )
    if resume is not None:
        if run.state == "failed":
            label = "Resume the wave once its lane is repaired"
        elif run.is_wave or run.wave_run is not None:
            label = "Resume the wave, which continues its interrupted unit runs"
        else:
            label = f"Resume every interrupted run of workflow `{run.workflow}`"
        proposals.append(ProposedAction(proposal_id=f"resume-{run_id}", label=label, argv=resume))
    proposals.append(
        ProposedAction(
            proposal_id=f"close-{run_id}",
            label="Close the run and keep its lane for manual follow-up",
            argv=["dop", "close", run_id, "--runs-dir", str(runs_dir)],
        )
    )
    return proposals


def format_options(proposals: Sequence[ProposedAction]) -> list[str]:
    lines = ["- Options (reply with `Go <proposal_id>` to execute):"]
    for idx, prop in enumerate(proposals, start=1):
        lines.append(f"  {idx}. [{prop.proposal_id}] {prop.label}: `{prop.command_text}`")
    return lines


def format_escalation_briefing(
    citation: EvidenceCitation,
    *,
    proposals: Sequence[ProposedAction] = (),
    non_goals: list[str] | None = None,
    inspect_command: str | None = None,
) -> str:
    """Build a concise Class A escalation briefing with its `Go`-gated commands."""
    bucket = classify_stop_bucket(citation)
    task_label = redact_field(citation.task_id or "wave")
    park_reason = redact_field(citation.park_reason or "")
    waiting = redact_field(citation.waiting or "")
    error = redact_field(citation.error or "")

    evidence_bits: list[str] = [f"run_id=`{citation.run_id}`"]
    if citation.node:
        evidence_bits.append(f"node=`{redact_field(citation.node)}`")
    if citation.exit_code is not None:
        evidence_bits.append(f"exit_code=`{citation.exit_code}`")
    if park_reason:
        evidence_bits.append(f"task.park=`{park_reason}`")
    if waiting:
        evidence_bits.append(f"waiting=`{waiting}`")
    if citation.findings:
        more = f" (+{len(citation.findings) - 1} more)" if len(citation.findings) > 1 else ""
        evidence_bits.append(f"findings=`{redact_field(citation.findings[0])}`{more}")
    if error:
        evidence_bits.append(f"error=`{error}`")

    lines = [
        f"Escalation: `{task_label}` stopped (`{redact_field(citation.status)}`)",
        f"- Evidence: {', '.join(evidence_bits)}",
        f"- Probable cause ({bucket}): {park_reason or waiting or error or 'see Class A journal'}",
    ]
    if non_goals:
        lines.append(f"- Non-Goal check: checked against {len(non_goals)} ROADMAP Non-Goal(s)")
    if proposals:
        lines.extend(format_options(proposals))
    else:
        command = inspect_command or f"dop report {citation.run_id}"
        lines.append(f"- Options: no command applies to this run now; inspect it with `{command}`")
    return "\n".join(lines)


def format_wave_briefing(
    *,
    round_id: str,
    ok: bool,
    landed: bool,
    units: list[dict[str, Any]],
    next_wave_candidates: list[str] | None = None,
    error: str | None = None,
    proposals: Sequence[ProposedAction] = (),
) -> str:
    """Build a concise Class A wave completion briefing.

    Each of `units` holds `unit_id`, `run_id`, `status` (as the unit run ended), `landed` (its lane
    reached the wave lane) and `error`."""
    statuses = ["landed" if u.get("landed") else str(u.get("status") or "unknown") for u in units]
    counted = [f"{statuses.count(s)} {s}" for s in ("landed", "failed", "parked")]
    others = sorted(set(statuses) - {"landed", "failed", "parked"})
    # redaction reads each status as it is written: rewording one would hide a secret from it
    counted += [f"{statuses.count(s)} {'not started' if s == 'not_started' else s}" for s in others]

    lines = [
        f"Wave briefing: `run_id={round_id}` ({'ok' if ok else 'failed'}, landed={landed})",
        f"- Units: {', '.join(redact_field(c) for c in counted)}",
    ]
    if error:
        lines.append(f"- Wave error: `{redact_field(error)}`")
    for unit, status in zip(units, statuses, strict=True):
        uid = redact_field(unit.get("unit_id") or unit.get("task_id") or "?")
        urid = redact_field(unit.get("run_id") or "none")
        uerr = f" ({redact_field(unit['error'])})" if unit.get("error") else ""
        lines.append(f"  - `{uid}`: status=`{redact_field(status)}` run_id=`{urid}`{uerr}")
    if next_wave_candidates:
        lines.append(f"- Draft next wave (awaiting `Go`): {', '.join(f'`{redact_field(t)}`' for t in next_wave_candidates)}")
    if proposals:
        lines.extend(format_options(proposals))
    return "\n".join(lines)


class CommandGate:
    """Persists proposed state-changing commands and executes them only on explicit operator `Go`.

    The proposals are changed under a file lock, so the daemon and a `dop pm` command share them."""

    def __init__(self, state_dir: Path, *, repo: Path) -> None:
        self._proposals_path = state_dir / "proposals.json"
        self._lock_path = state_dir / "proposals.lock"
        self._repo = repo

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self._proposals_path.is_file():
            return {}
        raw = json.loads(self._proposals_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        atomic_write(self._proposals_path, text.encode("utf-8"))

    def record_proposals(self, proposals: list[ProposedAction]) -> None:
        """Persist proposed actions so either Slack or terminal can approve them."""
        if not proposals:
            return
        with locked(self._lock_path):
            data = self._load()
            for prop in proposals:
                data[prop.proposal_id] = {
                    "proposal_id": prop.proposal_id,
                    "label": prop.label,
                    "argv": prop.argv,
                    "created_at": prop.created_at,
                }
            self._save(data)

    def list_proposals(self) -> list[ProposedAction]:
        """Return all pending proposals."""
        return [
            ProposedAction(
                proposal_id=item["proposal_id"],
                label=item["label"],
                argv=list(item["argv"]),
                created_at=item.get("created_at", ""),
            )
            for item in self._load().values()
        ]

    def _authorize(
        self, argv: list[str], *, operator_reply: str | None, stage: int, bot_user_id: str | None
    ) -> None:
        if is_read_only_command(argv):
            return
        if stage < 2:
            raise ApprovalRequiredError(
                f"Stage {stage} forbids executing state-changing command `{shlex.join(argv)}` without Stage 2+ and explicit Go"
            )
        if not operator_reply or parse_go(operator_reply, bot_user_id=bot_user_id) is None:
            raise ApprovalRequiredError(
                f"Refusing to execute `{shlex.join(argv)}` without explicit operator Go"
            )

    def execute(
        self,
        argv: list[str],
        *,
        operator_reply: str | None = None,
        stage: int = 1,
        bot_user_id: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute `argv` only if read-only or explicitly confirmed with operator `Go`."""
        self._authorize(argv, operator_reply=operator_reply, stage=stage, bot_user_id=bot_user_id)
        return subprocess.run(
            dop_command(argv),
            cwd=self._repo,
            capture_output=True,
            text=True,
            check=False,
            start_new_session=True,  # a Ctrl-C to the daemon leaves the command running
        )

    def approve_proposal(
        self,
        proposal_id: str,
        *,
        operator_reply: str,
        stage: int = 2,
        bot_user_id: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute a previously recorded proposal after verifying explicit operator `Go`.

        The proposal is taken before its command runs, so it runs once.

        Raises:
            UnknownProposalError: no proposal `proposal_id` is pending.
            ApprovalRequiredError: the reply or the stage does not allow the command.
        """
        with locked(self._lock_path):
            data = self._load()
            if proposal_id not in data:
                raise UnknownProposalError(proposal_id)
            if parse_go(operator_reply, bot_user_id=bot_user_id) != proposal_id:
                raise ApprovalRequiredError(f"Refusing to execute '{proposal_id}' without `Go {proposal_id}`")
            argv = list(data[proposal_id]["argv"])
            self._authorize(argv, operator_reply=operator_reply, stage=stage, bot_user_id=bot_user_id)
            del data[proposal_id]
            self._save(data)
        return self.execute(argv, operator_reply=operator_reply, stage=stage, bot_user_id=bot_user_id)
