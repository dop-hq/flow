"""PM agent service and daemon coordinating notifier events, heartbeat, Slack, and terminal."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from dopflow_pm.config import PmConfig, check_socket_dir
from dopflow_pm.evidence import (
    CommandGate,
    collect_run_evidence,
    format_escalation_briefing,
    format_wave_briefing,
    parse_go,
)
from dopflow_pm.heartbeat import StallAlert, check_stalled, query_dop_status
from dopflow_pm.memory import PmMemoryStore
from dopflow_pm.redact import OUTPUT_LIMIT, redact_field
from dopflow_pm.slack import SlackMessage, SlackSocketClient


class PmService:
    """Stateless PM agent handler operating over shared file-backed memory (ADR-0009)."""

    def __init__(
        self,
        config: PmConfig,
        *,
        repo: Path,
        notify_fn: Callable[[str], None] | None = None,
        harness_runner: Callable[[str, str], str] | None = None,
    ) -> None:
        self.config = config
        self.repo = repo.resolve()
        self.state_dir = config.resolved_state_dir(self.repo)
        self.runs_dir = config.resolved_runs_dir(self.repo)
        self.manual_path = config.resolved_manual_path(self.repo)
        self.memory = PmMemoryStore(state_dir=self.state_dir, repo=self.repo)
        self.gate = CommandGate(self.state_dir, repo=self.repo)
        self._notify_fn = notify_fn
        self._harness_runner = harness_runner

    def _emit(self, message: str) -> None:
        if self._notify_fn is not None:
            self._notify_fn(message)

    def handle_notifier_envelope(self, envelope: dict[str, Any]) -> str | None:
        """Process one serialized `PmNotifier` trigger envelope (Branch A or Branch B)."""
        trigger = str(envelope.get("trigger") or "")
        event = envelope.get("event")
        if not isinstance(event, dict):
            return None

        roadmap = self.memory.read_roadmap()
        if trigger in {"run_failed", "run_parked", "loop_exhausted"}:
            run_id = str(event.get("run_id") or "")
            unit_id = str(event.get("unit_id") or "")
            citation = collect_run_evidence(
                self.runs_dir,
                run_id,
                report={
                    "task_id": unit_id,
                    "status": event.get("status"),
                    "error": event.get("error"),
                },
            )
            briefing, proposals = format_escalation_briefing(citation, non_goals=roadmap.non_goals)
            self.gate.record_proposals(proposals)
            self.memory.ensure_initialized()
            self.memory.append_log(
                channel="notifier",
                topic=f"{trigger}:{unit_id or run_id}",
                outcome=f"briefed operator (run_id={run_id}, status={citation.status})",
            )
            self._emit(briefing)
            return briefing

        if trigger == "wave_completed":
            round_id = str(event.get("round_id") or "")
            ok = bool(event.get("ok"))
            landed = bool(event.get("landed"))
            raw_report = event.get("report")
            units_info: list[dict[str, Any]] = []
            if isinstance(raw_report, dict) and isinstance(raw_report.get("units"), list):
                units_info = [u for u in raw_report["units"] if isinstance(u, dict)]
            elif isinstance(event.get("units"), list):
                units_info = [
                    {"unit_id": u, "run_id": round_id, "status": "ok" if ok else "failed", "landed": landed}
                    for u in event["units"]
                ]
            briefing = format_wave_briefing(
                round_id=round_id,
                ok=ok,
                landed=landed,
                units=units_info,
                error=event.get("error") if isinstance(event.get("error"), str) else None,
            )
            self.memory.ensure_initialized()
            self.memory.append_log(
                channel="notifier",
                topic=f"wave_completed:{round_id}",
                outcome=f"ok={ok}, landed={landed}, units={len(units_info)}",
            )
            self._emit(briefing)
            return briefing

        return None

    def run_heartbeat(
        self,
        *,
        status_payload: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> list[StallAlert]:
        """Run deterministic stalled-run check; wakes/notifies only on genuine new stalls."""
        payload = status_payload if status_payload is not None else query_dop_status(self.repo)
        alerts = check_stalled(
            status_payload=payload,
            runs_dir=self.runs_dir,
            state_dir=self.state_dir,
            staleness_minutes=self.config.staleness_minutes,
            parked_staleness_minutes=self.config.parked_staleness_minutes,
            now=now,
        )
        for alert in alerts:
            msg = alert.format_message()
            self.memory.ensure_initialized()
            self.memory.append_log(
                channel="heartbeat",
                topic=f"{alert.kind}:{alert.run_id}",
                outcome=f"alerted after {alert.elapsed_minutes:.1f}m",
                now=now,
            )
            self._emit(msg)
        return alerts

    def handle_operator_message(
        self,
        text: str,
        *,
        channel: str,
        thread_history: list[str] | None = None,
        harness: str | None = None,
        bot_user_id: str | None = None,
    ) -> str:
        """Handle an operator message from Slack or terminal over shared `PM_STATE.md`."""
        self.memory.ensure_initialized()
        stripped = text.strip()

        proposal_id = parse_go(stripped, bot_user_id=bot_user_id)
        if proposal_id is not None:
            proc = self.gate.approve_proposal(
                proposal_id,
                operator_reply=stripped,
                stage=self.config.stage,
                bot_user_id=bot_user_id,
            )
            outcome = f"executed {proposal_id} (rc={proc.returncode})"
            self.memory.append_log(channel=channel, topic=f"go:{proposal_id}", outcome=outcome)
            out = redact_field((proc.stdout or proc.stderr or "").strip(), limit=OUTPUT_LIMIT, keep_tail=True)
            return f"Executed `{proposal_id}` (exit={proc.returncode}).\n{out}".strip()

        prompt = self.memory.render_session_prompt(
            manual_path=self.manual_path,
            trigger_summary=f"Operator message ({channel}): {stripped}",
            channel=channel,
            thread_history=thread_history,
        )
        chosen_harness = harness or self.config.runner.harness
        if self._harness_runner is not None:
            reply = self._harness_runner(chosen_harness, prompt)
        else:
            reply = self._invoke_terminal_harness(chosen_harness, prompt)

        self.memory.append_log(channel=channel, topic="operator_message", outcome=stripped[:120])
        if self.memory.needs_distillation(self.config.state_max_lines):
            self.memory.append_log(
                channel="distill",
                topic="PM_STATE_guard",
                outcome=f"line_count={self.memory.state_line_count()} exceeded {self.config.state_max_lines}",
            )
        return reply

    def handle_slack_message(self, message: SlackMessage, thread_history: list[str]) -> str:
        """Handle one inbound Slack message."""
        return self.handle_operator_message(
            message.text,
            channel=f"slack:{message.channel}",
            thread_history=thread_history,
            bot_user_id=message.bot_user_id,
        )

    def _invoke_terminal_harness(self, harness: str, prompt: str) -> str:
        """Invoke a short-lived local terminal harness (`claude` or `agy`) in print mode."""
        if self.config.runner.command:
            argv = list(self.config.runner.command)
        elif harness == "claude":
            argv = ["claude", "-p", prompt]
        elif harness == "agy":
            argv = ["agy", "-p", prompt]
        else:
            raise ValueError(f"Unsupported PM harness '{harness}'")
        proc = subprocess.run(
            argv,
            cwd=self.repo,
            capture_output=True,
            text=True,
            timeout=self.config.runner.timeout_seconds,
            check=False,
        )
        return (proc.stdout or proc.stderr or "").strip()


class PmDaemon:
    """Local daemon listening on Unix socket for `PmNotifier`, running heartbeat and Slack."""

    def __init__(self, service: PmService) -> None:
        self.service = service
        self.socket_path = service.config.resolved_socket_path(service.repo)
        self.inbox_path = service.config.resolved_inbox_path(service.repo)

    def drain_inbox(self) -> list[str]:
        """Process any spooled notifier events in `inbox.jsonl`."""
        if not self.inbox_path.is_file():
            return []
        lines = self.inbox_path.read_text(encoding="utf-8").splitlines()
        self.inbox_path.write_text("", encoding="utf-8")
        outputs: list[str] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                envelope = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(envelope, dict):
                out = self.service.handle_notifier_envelope(envelope)
                if out:
                    outputs.append(out)
        return outputs

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.read()
            for line in raw.decode("utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    envelope = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(envelope, dict):
                    self.service.handle_notifier_envelope(envelope)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _heartbeat_loop(self, stop_event: asyncio.Event) -> None:
        interval = self.service.config.heartbeat_interval_seconds
        while not stop_event.is_set():
            self.service.run_heartbeat()
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Start Unix socket listener, drain spool, run heartbeat loop and optional Slack."""
        if self.service.config.slack.enabled and not self.service.config.slack.resolved_allowed_user_ids():
            raise ValueError(
                "pm.slack.enabled is true but pm.slack.allowed_user_ids is empty; "
                "set at least one Slack member ID in pm.slack.allowed_user_ids before starting Slack"
            )

        stop = stop_event or asyncio.Event()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        check_socket_dir(self.socket_path.parent)
        if self.socket_path.exists():
            os.unlink(self.socket_path)

        self.drain_inbox()
        server = await asyncio.start_unix_server(self._handle_client, path=str(self.socket_path))
        tasks: list[asyncio.Task[Any]] = [asyncio.create_task(self._heartbeat_loop(stop))]

        if self.service.config.slack.enabled:
            slack_client = SlackSocketClient(
                self.service.config.slack,
                on_message=self.service.handle_slack_message,
                state_dir=self.service.state_dir,
            )
            self.service._notify_fn = slack_client.send_briefing
            tasks.append(asyncio.create_task(slack_client.run_forever(stop)))

        try:
            async with server:
                await stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.socket_path.exists():
                os.unlink(self.socket_path)
