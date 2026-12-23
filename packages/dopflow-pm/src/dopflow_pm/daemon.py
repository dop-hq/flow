"""PM agent service and daemon coordinating notifier events, heartbeat, Slack, and terminal."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from dopflow.plugin import (
    RoundEnded,
    UnitEnded,
    UnitRunEndedEvent,
    read_events,
)
from dopflow_pm import spool
from dopflow_pm.config import PmConfig, check_socket_dir
from dopflow_pm.evidence import (
    ApprovalRequiredError,
    CommandGate,
    EvidenceCitation,
    ProposedAction,
    UnknownProposalError,
    collect_run_evidence,
    format_escalation_briefing,
    format_wave_briefing,
    parse_go,
    propose_actions,
)
from dopflow_pm.heartbeat import AlertKind, HeartbeatStateStore, StallAlert, check_stalled
from dopflow_pm.memory import PmMemoryStore
from dopflow_pm.redact import OUTPUT_LIMIT, redact_field
from dopflow_pm.runs import (
    DopStatusError,
    RunScanner,
    RunSummary,
    Scheduling,
    observe,
    query_dop_status,
)
from dopflow_pm.slack import SlackMessage, SlackSocketClient

_ESCALATION_TRIGGERS = frozenset({"run_failed", "run_parked", "loop_exhausted"})


class DaemonError(RuntimeError):
    """The daemon cannot start, or one of its tasks ended while it should run."""


class DeliveryError(RuntimeError):
    """A message could not be sent to the operator."""


class PmService:
    """Stateless PM agent handler operating over shared file-backed memory (ADR-0009)."""

    def __init__(
        self,
        config: PmConfig,
        *,
        repo: Path,
        notify_fn: Callable[[str], None] | None = None,
        harness_runner: Callable[[str, str], str] | None = None,
        status_fn: Callable[[], Mapping[str, Any]] | None = None,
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
        self._status_fn = status_fn or (lambda: query_dop_status(self.repo, self.runs_dir))
        self._scanner = RunScanner(self.runs_dir)

    def use_slack(self, client: SlackSocketClient) -> None:
        """Send messages to the channel of `client`; without a channel they keep going where they did."""
        if client.config.channel:
            self._notify_fn = client.send_briefing

    def notify(self, message: str) -> None:
        """Send `message` to the operator.

        Raises:
            DeliveryError: it could not be sent.
        """
        if self._notify_fn is None:
            return
        try:
            self._notify_fn(message)
        except Exception as exc:
            raise DeliveryError(f"{type(exc).__name__}: {exc}") from exc

    # ------------------------------------------------------------------ runs

    def _observe(self) -> tuple[dict[str, RunSummary], Scheduling]:
        return observe(self._scanner, self._status_fn)

    def _propose(
        self, run_id: str, runs: Mapping[str, RunSummary], scheduling: Scheduling
    ) -> list[ProposedAction]:
        proposals = propose_actions(
            run_id,
            runs,
            scheduling=scheduling,
            repo=self.repo,
            runs_dir=self.runs_dir,
            policy_path=self.config.policy_path,
        )
        self.gate.record_proposals(proposals)
        return proposals

    def _proposals_now(self, run_id: str, *, ended_wave: str | None = None) -> list[ProposedAction]:
        """The recorded proposals for `run_id`; none when `dop status` cannot be read."""
        try:
            runs, scheduling = self._observe()
        except (DopStatusError, OSError) as exc:
            print(f"dopflow-pm: no commands proposed for {run_id}: {exc}", file=sys.stderr)
            return []
        if ended_wave is not None:
            scheduling = scheduling.without_wave(ended_wave)
        return self._propose(run_id, runs, scheduling)

    def _inspect_command(self, run_id: str) -> str:
        return shlex.join(["dop", "report", run_id, "--runs-dir", str(self.runs_dir)])

    def _escalation(self, citation: EvidenceCitation, proposals: list[ProposedAction]) -> str:
        return format_escalation_briefing(
            citation,
            proposals=proposals,
            non_goals=self.memory.read_roadmap().non_goals,
            inspect_command=self._inspect_command(citation.run_id),
        )

    def brief_run(
        self, run_id: str, *, report: Mapping[str, Any] | None = None
    ) -> tuple[str, list[ProposedAction]]:
        """The escalation briefing of run `run_id` and the proposals it offers, recorded for `Go`.

        Raises:
            LookupError: `run_id` names no run.
        """
        citation = collect_run_evidence(self.runs_dir, run_id, report=report)
        proposals = self._proposals_now(run_id)
        return self._escalation(citation, proposals), proposals

    # ------------------------------------------------------------------ notifier events

    def handle_notifier_envelope(self, envelope: Mapping[str, Any]) -> str | None:
        """Process one serialized `PmNotifier` trigger envelope (Branch A or Branch B).

        Raises:
            pydantic.ValidationError: the envelope carries no event of its trigger.
            DeliveryError: the briefing could not be sent.
        """
        trigger = str(envelope.get("trigger") or "")
        if trigger in _ESCALATION_TRIGGERS:
            return self._escalate_unit(trigger, UnitEnded.model_validate(envelope.get("event")))
        if trigger == "wave_completed":
            return self._brief_wave(RoundEnded.model_validate(envelope.get("event")))
        return None

    def _escalate_unit(self, trigger: str, event: UnitEnded) -> str:
        run_id = event.run_id or ""
        try:
            briefing, _ = self.brief_run(run_id, report=event.report)
        except LookupError:  # the run directory is gone, or the unit never started
            citation = EvidenceCitation(
                run_id=run_id or "none",
                task_id=event.unit_id,
                status=event.status,
                error=event.error,
            )
            briefing = self._escalation(citation, [])
        self.notify(briefing)
        self.memory.ensure_initialized()
        self.memory.append_log(
            channel="notifier",
            topic=f"{trigger}:{event.unit_id or run_id}",
            outcome=f"briefed operator (run_id={run_id}, status={event.status})",
        )
        return briefing

    def _wave_units(self, event: RoundEnded) -> list[dict[str, Any]]:
        """How each unit of the wave ended, from the wave's journal and its report."""
        parks: dict[str, str] = {}
        reported: dict[str, dict[str, Any]] = {}
        for unit_run in event.report.get("unit_runs") or []:
            tasks = [t for t in unit_run.get("tasks") or [] if isinstance(t, dict)]
            reasons = dict.fromkeys(str(t["park"]["reason"]) for t in tasks if t.get("park"))
            run_id = str(unit_run.get("run_id"))
            if reasons:
                parks[run_id] = "; ".join(reasons)
            for task in tasks:
                reported[str(task.get("task"))] = {"run_id": run_id, "status": unit_run.get("outcome")}
        try:
            events = read_events(self.runs_dir, event.round_id)
        except LookupError:
            events = []
        ends = {e.unit: e for e in events if isinstance(e, UnitRunEndedEvent)}

        units: list[dict[str, Any]] = []
        for unit_id in dict.fromkeys([*event.units, *ends]):
            end = ends.get(unit_id)
            unit: dict[str, Any]
            if end is not None:
                unit = {
                    "unit_id": unit_id,
                    "run_id": end.run_id,
                    "status": end.status,
                    "landed": end.landed,
                    "error": end.error,
                }
            else:
                found = reported.get(unit_id, {})
                unit = {
                    "unit_id": unit_id,
                    "run_id": found.get("run_id"),
                    "status": found.get("status") or ("not_started" if events else "unknown"),
                    "landed": False,
                    "error": None,
                }
            park = parks.get(str(unit["run_id"]))
            if park and park not in (unit["error"] or ""):
                unit["error"] = f"{unit['error']}; {park}" if unit["error"] else park
            units.append(unit)
        return units

    def _brief_wave(self, event: RoundEnded) -> str:
        units = self._wave_units(event)
        proposals = [] if event.ok else self._proposals_now(event.round_id, ended_wave=event.round_id)
        briefing = format_wave_briefing(
            round_id=event.round_id,
            ok=event.ok,
            landed=event.landed,
            units=units,
            error=event.error,
            proposals=proposals,
        )
        self.notify(briefing)
        self.memory.ensure_initialized()
        self.memory.append_log(
            channel="notifier",
            topic=f"wave_completed:{event.round_id}",
            outcome=f"ok={event.ok}, landed={event.landed}, units={len(units)}",
        )
        return briefing

    # ------------------------------------------------------------------ heartbeat

    def run_heartbeat(self, *, now: datetime | None = None) -> list[StallAlert]:
        """Run deterministic stalled-run check; wakes/notifies only on parked runs and new stalls.

        A parked run is told as an escalation briefing, a stall as a one-line alarm. An alert that
        could not be sent is raised again by the next check.

        Raises:
            DopStatusError: `dop status` failed.
            DeliveryError: an alert could not be sent.
        """
        runs, scheduling = self._observe()

        def recommend(run: RunSummary, kind: AlertKind) -> tuple[str, str | None]:
            if kind == "active_stalled":
                return shlex.join(["dop", "tail", run.run_id, "--runs-dir", str(self.runs_dir)]), None
            proposals = self._propose(run.run_id, runs, scheduling)
            if proposals:
                return proposals[0].command_text, proposals[0].proposal_id
            return self._inspect_command(run.run_id), None

        alerts = check_stalled(
            runs=runs,
            scheduling=scheduling,
            state_dir=self.state_dir,
            recommend=recommend,
            staleness_minutes=self.config.staleness_minutes,
            parked_staleness_minutes=self.config.parked_staleness_minutes,
            now=now,
        )
        failure: DeliveryError | None = None
        for alert in alerts:
            try:
                if alert.kind == "parked":
                    citation = collect_run_evidence(self.runs_dir, alert.run_id)
                    proposals = self._propose(alert.run_id, runs, scheduling)
                    self.notify(self._escalation(citation, proposals))
                else:
                    self.notify(alert.format_message())
            except LookupError:
                continue  # removed since the check
            except DeliveryError as exc:
                HeartbeatStateStore(self.state_dir).forget(alert.key)
                failure = exc
                continue
            self.memory.ensure_initialized()
            self.memory.append_log(
                channel="heartbeat",
                topic=alert.key,
                outcome=f"alerted after {alert.elapsed_minutes:.1f}m",
                now=now,
            )
        if failure is not None:
            raise failure
        return alerts

    # ------------------------------------------------------------------ operator messages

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
            return self._go(proposal_id, stripped, channel=channel, bot_user_id=bot_user_id)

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

    def _go(self, proposal_id: str, reply: str, *, channel: str, bot_user_id: str | None) -> str:
        try:
            proc = self.gate.approve_proposal(
                proposal_id,
                operator_reply=reply,
                stage=self.config.stage,
                bot_user_id=bot_user_id,
            )
        except UnknownProposalError:
            return f"No pending proposal `{proposal_id}`; nothing was executed."
        except ApprovalRequiredError as exc:
            return f"Not executed: {exc}"
        verb = "executed" if proc.returncode == 0 else "failed"
        self.memory.append_log(
            channel=channel, topic=f"go:{proposal_id}", outcome=f"{verb} {proposal_id} (rc={proc.returncode})"
        )
        if proc.returncode == 0:
            output = proc.stdout or proc.stderr or ""
        else:
            output = "\n".join(filter(None, [proc.stdout, proc.stderr]))
        out = redact_field(output.strip(), limit=OUTPUT_LIMIT, keep_tail=True)
        return f"{verb.capitalize()} `{proposal_id}` (exit={proc.returncode}).\n{out}".strip()

    def handle_slack_message(self, message: SlackMessage, thread_history: list[str]) -> str:
        """Handle one inbound Slack message."""
        return self.handle_operator_message(
            message.text,
            channel=f"slack:{message.channel}",
            thread_history=thread_history,
            bot_user_id=message.bot_user_id,
        )

    def _invoke_terminal_harness(self, harness: str, prompt: str) -> str:
        """Invoke a short-lived local terminal harness (`claude` or `agy`) in print mode.

        Raises:
            RuntimeError: the harness exited non-zero.
            subprocess.TimeoutExpired: it ran past `pm.runner.timeout_seconds`.
        """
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
        if proc.returncode != 0:
            output = redact_field((proc.stderr or proc.stdout or "").strip(), keep_tail=True)
            raise RuntimeError(f"harness `{argv[0]}` ended with exit {proc.returncode}: {output}")
        return (proc.stdout or proc.stderr or "").strip()


class PmDaemon:
    """Local daemon listening on Unix socket for `PmNotifier`, running heartbeat and Slack.

    Every notifier event goes through the inbox spool and leaves it once its briefing is sent."""

    def __init__(self, service: PmService) -> None:
        self.service = service
        self.socket_path = service.config.resolved_socket_path(service.repo)
        self.inbox_path = service.config.resolved_inbox_path(service.repo)

    def drain_inbox(self) -> list[str]:
        """Brief every spooled notifier event. An event whose briefing cannot be sent stays for the
        next call; a line that is no event is set aside in `inbox.rejected.jsonl`."""
        outputs: list[str] = []
        with spool.locked(self.inbox_path.with_name("drain.lock")):
            for _ in range(2):  # what an earlier call left, then the inbox
                taken = spool.take(self.inbox_path)
                if taken is None or not self._deliver(taken, outputs):
                    break
        return outputs

    def _deliver(self, taken: Path, outputs: list[str]) -> bool:
        """Brief the events in `taken`, adding what was sent to `outputs`; False when a briefing
        could not be sent."""
        remaining = spool.lines(taken)
        while remaining:
            line = remaining[0]
            try:
                envelope = json.loads(line)
                if not isinstance(envelope, dict):
                    raise TypeError("not a JSON object")
                out = self.service.handle_notifier_envelope(envelope)
            except DeliveryError as exc:
                print(f"dopflow-pm: {len(remaining)} event(s) kept, sending failed: {exc}", file=sys.stderr)
                return False
            except Exception as exc:  # noqa: BLE001 - one bad event must not hold back the others
                rejected = spool.rejected_path(self.inbox_path)
                print(f"dopflow-pm: event set aside in {rejected}: {exc}", file=sys.stderr)
                with rejected.open("ab") as fh:
                    fh.write(line + b"\n")
                out = None
            remaining = remaining[1:]
            spool.keep(taken, remaining)
            if out:
                outputs.append(out)
        spool.keep(taken, [])
        return True

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await reader.read()
            if raw.strip():
                spool.append(self.inbox_path, raw)
                await asyncio.to_thread(self.drain_inbox)
        except OSError as exc:
            print(f"dopflow-pm: cannot take a notifier event: {exc}", file=sys.stderr)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _heartbeat_loop(self, stop_event: asyncio.Event) -> None:
        """Drain the spool and check the runs every interval. A failure is told once and the loop
        goes on."""
        interval = self.service.config.heartbeat_interval_seconds
        steps: list[tuple[str, Callable[[], object]]] = [
            ("delivering spooled events", self.drain_inbox),
            ("heartbeat", self.service.run_heartbeat),
        ]
        reported: dict[str, str] = {}
        while not stop_event.is_set():
            for name, step in steps:
                try:
                    await asyncio.to_thread(step)
                    reported.pop(name, None)
                except Exception as exc:  # noqa: BLE001 - the next beat tries again
                    message = f"dopflow-pm: {name} failed: {type(exc).__name__}: {redact_field(str(exc))}"
                    if reported.get(name) == message:
                        continue
                    reported[name] = message
                    print(message, file=sys.stderr)
                    try:
                        await asyncio.to_thread(self.service.notify, message)
                    except DeliveryError as send_exc:
                        print(f"dopflow-pm: sending failed: {send_exc}", file=sys.stderr)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    def _slack_client(self) -> SlackSocketClient | None:
        """The Slack client of an enabled Slack frontend.

        Raises:
            ValueError: no user is allowed to write to the agent.
            DaemonError: a token is missing.
        """
        config = self.service.config.slack
        if not config.enabled:
            return None
        if not config.resolved_allowed_user_ids():
            raise ValueError(
                "pm.slack.enabled is true but pm.slack.allowed_user_ids is empty; "
                "set at least one Slack member ID in pm.slack.allowed_user_ids before starting Slack"
            )
        state_dir = self.service.state_dir
        for name, token in (
            (config.app_token_env, config.app_token(state_dir=state_dir)),
            (config.bot_token_env, config.bot_token(state_dir=state_dir)),
        ):
            if not token:
                raise DaemonError(
                    f"pm.slack.enabled is true but the token {name} is set neither in the environment nor in slack.env"
                )
        return SlackSocketClient(config, on_message=self.service.handle_slack_message, state_dir=state_dir)

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Start the Unix socket listener, the heartbeat loop and optional Slack, until
        `stop_event` is set.

        Raises:
            DaemonError: Slack lacks a token, or a task ended while the daemon should run.
        """
        slack_client = self._slack_client()
        stop = stop_event or asyncio.Event()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        check_socket_dir(self.socket_path.parent)
        if self.socket_path.exists():
            os.unlink(self.socket_path)
        if slack_client is not None:
            self.service.use_slack(slack_client)

        server = await asyncio.start_unix_server(self._handle_client, path=str(self.socket_path))
        tasks: dict[asyncio.Task[Any], str] = {asyncio.create_task(self._heartbeat_loop(stop)): "heartbeat"}
        if slack_client is not None:
            tasks[asyncio.create_task(slack_client.run_forever(stop))] = "slack"
        stopped = asyncio.create_task(stop.wait())

        try:
            async with server:
                done, _ = await asyncio.wait({stopped, *tasks}, return_when=asyncio.FIRST_COMPLETED)
                if not stop.is_set():
                    for task in done:
                        if task in tasks:
                            cause = None if task.cancelled() else task.exception()
                            detail = f": {cause}" if cause else ""
                            raise DaemonError(f"the {tasks[task]} task ended{detail}") from cause
        finally:
            for task in (stopped, *tasks):
                task.cancel()
            await asyncio.gather(stopped, *tasks, return_exceptions=True)
            if self.socket_path.exists():
                os.unlink(self.socket_path)
