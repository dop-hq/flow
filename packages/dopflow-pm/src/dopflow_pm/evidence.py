"""Class A evidence reader, briefing formatter, and explicit `Go` command gate.

The PM agent reads Class A evidence only (`dop status`, `dop report`, `dop audit`, `events.jsonl`,
and redacted `exec` log tails) and never opens Class C runner session logs (`logs/*.jsonl`).
State-changing `dop` commands and board writes require explicit operator `Go`.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dopflow_pm.redact import redact, redact_field


class ClassAViolationError(PermissionError):
    """Raised when code attempts to read a Class C runner session log (`logs/*.jsonl`)."""


class ApprovalRequiredError(PermissionError):
    """Raised when a state-changing command is invoked without explicit operator `Go`."""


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
    park_reason: str | None = None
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


def read_journal_events(runs_dir: Path, run_id: str) -> list[dict[str, Any]]:
    """Read Class A `events.jsonl` entries for `run_id`."""
    events_path = assert_class_a_path(runs_dir / run_id / "events.jsonl")
    if not events_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in events_path.read_text(encoding="utf-8", errors="replace").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def collect_run_evidence(
    runs_dir: Path,
    run_id: str,
    *,
    report: dict[str, Any] | None = None,
) -> EvidenceCitation:
    """Extract Class A evidence (`run_id`, node, exit code, findings, park reason) for one run."""
    events = read_journal_events(runs_dir, run_id)
    task_id: str | None = None
    node: str | None = None
    status = "unknown"
    exit_code: int | None = None
    findings: list[str] = []
    park_reason: str | None = None
    error: str | None = None
    exec_tail: str | None = None
    last_event_ts: str | None = None

    for ev in events:
        if isinstance(ev.get("ts"), str):
            last_event_ts = ev["ts"]
        kind = ev.get("kind") or ev.get("event")
        if isinstance(ev.get("task_id"), str) and not task_id:
            task_id = ev["task_id"]
        if isinstance(ev.get("only_task"), str) and not task_id:
            task_id = ev["only_task"]
        if kind in {"node_started", "node_ended", "node_failed"}:
            ev_node = ev.get("node") or ev.get("step")
            if isinstance(ev_node, str):
                node = ev_node
            if isinstance(ev.get("exit_code"), int):
                exit_code = ev["exit_code"]
            if isinstance(ev.get("error"), str):
                error = ev["error"]
            outputs = ev.get("outputs")
            if isinstance(outputs, dict):
                raw_findings = outputs.get("review.findings")
                if isinstance(raw_findings, list):
                    for item in raw_findings:
                        if isinstance(item, dict):
                            loc = f"{item.get('file', '?')}:{item.get('line', '?')}"
                            sev = item.get("severity", "info")
                            body = item.get("body") or item.get("message") or ""
                            findings.append(f"[{sev}] {loc} {body}".strip())
                park = outputs.get("task.park")
                if isinstance(park, dict) and park.get("reason"):
                    park_reason = str(park["reason"])
                elif isinstance(park, str) and park.strip():
                    park_reason = park.strip()
        if kind in {"run_ended", "run_failed"}:
            if isinstance(ev.get("status"), str):
                status = ev["status"]
            if isinstance(ev.get("error"), str):
                error = ev["error"]
        if kind == "task_parked":
            status = "parked"
            if isinstance(ev.get("reason"), str):
                park_reason = ev["reason"]

    if report:
        task_id = task_id or (str(report["task_id"]) if report.get("task_id") else None)
        if isinstance(report.get("status"), str):
            status = report["status"]
        if isinstance(report.get("error"), str) and not error:
            error = report["error"]

    # Read redacted exec log tail if a Class A exec log exists under artifacts/
    artifacts_dir = runs_dir / run_id / "artifacts"
    if artifacts_dir.is_dir():
        exec_logs = sorted(artifacts_dir.glob("*exec*.log")) + sorted(artifacts_dir.glob("*exec*.txt"))
        if exec_logs:
            target = assert_class_a_path(exec_logs[-1])
            exec_tail = redact_exec_text(target.read_text(encoding="utf-8", errors="replace"))

    return EvidenceCitation(
        run_id=run_id,
        task_id=task_id,
        node=node,
        status=status,
        exit_code=exit_code,
        findings=findings,
        park_reason=park_reason,
        error=error,
        exec_tail=exec_tail,
        last_event_ts=last_event_ts,
    )


def classify_stop_bucket(citation: EvidenceCitation) -> str:
    """Classify a run stop into `product decision`, `code/test regression`, or `transient infra/quota`."""
    if citation.status == "parked" or citation.park_reason:
        return "product decision"
    err = (citation.error or "").lower()
    if any(tok in err for tok in ("quota", "limit", "timeout", "connection", "502", "503", "rate")):
        return "transient infra/quota"
    return "code/test regression"


def format_escalation_briefing(
    citation: EvidenceCitation,
    *,
    non_goals: list[str] | None = None,
) -> tuple[str, list[ProposedAction]]:
    """Build a concise Class A escalation briefing and proposed `Go`-gated commands."""
    bucket = classify_stop_bucket(citation)
    node_label = redact_field(citation.node or "unknown-node")
    task_label = redact_field(citation.task_id or "unknown-task")
    park_reason = redact_field(citation.park_reason or "")
    error = redact_field(citation.error or "")

    evidence_bits: list[str] = [f"run_id=`{citation.run_id}`", f"node=`{node_label}`"]
    if citation.exit_code is not None:
        evidence_bits.append(f"exit_code=`{citation.exit_code}`")
    if park_reason:
        evidence_bits.append(f"task.park=`{park_reason}`")
    if citation.findings:
        evidence_bits.append(f"findings=`{redact_field(citation.findings[0])}`")
    if error:
        evidence_bits.append(f"error=`{error}`")

    proposals = [
        ProposedAction(
            proposal_id=f"resume-{citation.run_id}",
            label="Resume run after fixing/confirming inputs",
            argv=["dop", "resume", citation.run_id],
        ),
        ProposedAction(
            proposal_id=f"close-{citation.run_id}",
            label="Close unfinished run and keep lane for manual follow-up",
            argv=["dop", "close", citation.run_id],
        ),
    ]

    lines = [
        f"Escalation: `{task_label}` stopped (`{redact_field(citation.status)}`)",
        f"- Evidence: {', '.join(evidence_bits)}",
        f"- Probable cause ({bucket}): {park_reason or error or 'see Class A journal'}",
    ]
    if non_goals:
        lines.append(f"- Non-Goal check: checked against {len(non_goals)} ROADMAP Non-Goal(s)")
    lines.append("- Options (reply with `Go <proposal_id>` to execute):")
    for idx, prop in enumerate(proposals, start=1):
        lines.append(f"  {idx}. [{prop.proposal_id}] {prop.label}: `{prop.command_text}`")
    return "\n".join(lines), proposals


def format_wave_briefing(
    *,
    round_id: str,
    ok: bool,
    landed: bool,
    units: list[dict[str, Any]],
    next_wave_candidates: list[str] | None = None,
    error: str | None = None,
) -> str:
    """Build a concise Class A wave completion briefing."""
    landed_units = [u for u in units if u.get("landed")]
    failed_units = [u for u in units if u.get("status") == "failed"]
    parked_units = [u for u in units if u.get("status") == "parked"]

    lines = [
        f"Wave briefing: `run_id={round_id}` ({'ok' if ok else 'failed'}, landed={landed})",
        f"- Units: {len(landed_units)} landed, {len(failed_units)} failed, {len(parked_units)} parked",
    ]
    if error:
        lines.append(f"- Wave error: `{redact_field(error)}`")
    for unit in units:
        uid = redact_field(unit.get("unit_id") or unit.get("task_id") or "?")
        urid = redact_field(unit.get("run_id") or round_id)
        ustatus = redact_field(unit.get("status") or "unknown")
        uerr = f" ({redact_field(unit['error'])})" if unit.get("error") else ""
        lines.append(f"  - `{uid}`: status=`{ustatus}` run_id=`{urid}`{uerr}")
    if next_wave_candidates:
        lines.append(f"- Draft next wave (awaiting `Go`): {', '.join(f'`{redact_field(t)}`' for t in next_wave_candidates)}")
    return "\n".join(lines)


class CommandGate:
    """Persists proposed state-changing commands and executes them only on explicit operator `Go`."""

    def __init__(self, state_dir: Path, *, repo: Path) -> None:
        self._proposals_path = state_dir / "proposals.json"
        self._repo = repo

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self._proposals_path.is_file():
            return {}
        raw = json.loads(self._proposals_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self._proposals_path.parent.mkdir(parents=True, exist_ok=True)
        self._proposals_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def record_proposals(self, proposals: list[ProposedAction]) -> None:
        """Persist proposed actions so either Slack or terminal can approve them."""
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

    def execute(
        self,
        argv: list[str],
        *,
        operator_reply: str | None = None,
        stage: int = 1,
        bot_user_id: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute `argv` only if read-only or explicitly confirmed with operator `Go`."""
        if not is_read_only_command(argv):
            if stage < 2:
                raise ApprovalRequiredError(
                    f"Stage {stage} forbids executing state-changing command `{shlex.join(argv)}` without Stage 2+ and explicit Go"
                )
            if not operator_reply or parse_go(operator_reply, bot_user_id=bot_user_id) is None:
                raise ApprovalRequiredError(
                    f"Refusing to execute `{shlex.join(argv)}` without explicit operator Go"
                )
        return subprocess.run(argv, cwd=self._repo, capture_output=True, text=True, check=False)

    def approve_proposal(
        self,
        proposal_id: str,
        *,
        operator_reply: str,
        stage: int = 2,
        bot_user_id: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute a previously recorded proposal after verifying explicit operator `Go`."""
        data = self._load()
        if proposal_id not in data:
            raise KeyError(f"Unknown proposal_id '{proposal_id}'")
        if parse_go(operator_reply, bot_user_id=bot_user_id) != proposal_id:
            raise ApprovalRequiredError(f"Refusing to execute '{proposal_id}' without `Go {proposal_id}`")
        argv = list(data[proposal_id]["argv"])
        result = self.execute(argv, operator_reply=operator_reply, stage=stage, bot_user_id=bot_user_id)
        del data[proposal_id]
        self._save(data)
        return result
