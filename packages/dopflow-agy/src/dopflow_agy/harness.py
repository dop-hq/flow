"""Antigravity CLI (`agy -p … --output-format stream-json`) harness adapter.

A failed session counts as an account limit only when agy's own report says so (`LIMIT_TEXT` in
the result's `error` or on stderr); the model's answer is no such signal.

agy reports the usage of a result event cumulatively for the conversation, also after a resume, and
the usage of each step for that step alone. An attempt holds the result's figures less the `prior_*`
totals of the session's earlier attempts, and never less than the sum of its own steps; without a
result event it holds that sum.

A prompt too large for one argument (`fits_one_argument`) reaches `agy` on stdin, as a
`--input-format stream-json` user message.

Two verified `agy` quirks are handled here:

a) For longer commands `agy` prefixes `Duration: …` before `Command exited with code N.\\n\\nCommand
   output:\\n…`; `parse_agy_command_output` reads exit code and body with and without that line.
b) Permission denials surface in `tool_info.error.message` as `denied by pre-tool hook` / `denied by hook` /
   `Permission denied`; they normalize to `denied_by_hook` (`denials += 1`), never a failed run.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from dopflow.plugin import (
    EventCallback,
    LogStep,
    ProcessSpawner,
    RateWindow,
    SessionRequest,
    SessionResult,
    SessionStats,
    TokenUsage,
    default_process_spawner,
    ended_by_cancel,
    fits_one_argument,
    tier_effort,
)
from dopflow_agy.usage import AgyUsageReader

BASH_TOOLS = frozenset({"run_command"})
HOOKS_KEY = "dopflow"

DENIED = re.compile(
    r"Permission denied|denied by (?:pre-tool )?hook|blocked by (?:pre-tool )?hook|dopflow:",
    re.IGNORECASE,
)
FAILED_STATUS = frozenset({"ERROR", "CANCELED", "INTERRUPTED", "INVALID"})
LIMIT_TEXT = re.compile(
    r"rate.?limit|usage limit|quota|limit reached|resource.?exhausted|\b429\b", re.IGNORECASE
)
NO_SESSION = re.compile(
    r"conversation.*not found|no conversation|unknown conversation|invalid conversation",
    re.IGNORECASE,
)
_FIXED_EFFORT = re.compile(r"orchestrator|-(?:low|medium|high|xhigh|max)$", re.IGNORECASE)
_HEAD = re.compile(r"^(?:Duration:[^\n]*\n)?Command exited with code (-?\d+)\.\s*")


# ------------------------------------------------------------------ output normalization


@dataclass(frozen=True)
class AgyCommandResult:
    """A normalized `run_command` outcome."""

    kind: Literal["ok", "failed", "denied_by_hook"]
    exit_code: int | None
    body: str
    reason: str = ""


def parse_agy_command_output(output: Any, error: Any = None) -> AgyCommandResult:
    """Exit code and cleaned body of a `run_command` result, with or without a `Duration:` line."""
    if error:
        msg = str(error.get("message", error) if isinstance(error, dict) else error).strip()
        if DENIED.search(msg):
            return AgyCommandResult(kind="denied_by_hook", exit_code=None, body="", reason=msg)
        return AgyCommandResult(kind="failed", exit_code=1, body=msg)
    text = str(output if output is not None else "").replace("\r\n", "\n")
    head = _HEAD.match(text)
    code = int(head.group(1)) if head else 0
    body = text[head.end() :] if head else text
    if body.startswith("Command output:\n"):
        body = body[len("Command output:\n") :]
    elif body.startswith("Command output:"):
        body = body[len("Command output:") :].lstrip("\n")
    return AgyCommandResult(kind="ok" if code == 0 else "failed", exit_code=code, body=body)


def agy_tokens_of(usage: dict[str, Any] | None) -> int:
    if not usage:
        return 0
    return int(
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_read_tokens") or 0)
        + (usage.get("output_tokens") or 0)
    )


def agy_usage_of(usage: dict[str, Any] | None) -> TokenUsage:
    """The token split of an agy `usage` object; `output_tokens` include the `thinking_tokens`."""
    u = usage or {}
    return TokenUsage(
        input=int(u.get("input_tokens") or 0),
        output=int(u.get("output_tokens") or 0),
        thinking=int(u.get("thinking_tokens") or 0),
        cache_read=int(u.get("cache_read_tokens") or 0),
    )


def _less(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    return TokenUsage(**{k: max(0, getattr(a, k) - getattr(b, k)) for k in TokenUsage.model_fields})


def _larger(a: TokenUsage, b: TokenUsage) -> TokenUsage:
    return TokenUsage(**{k: max(getattr(a, k), getattr(b, k)) for k in TokenUsage.model_fields})


class AgyStreamSummary:
    """Incremental fold of `agy` stream-json events (shared by live callbacks and the final result)."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.model: str | None = None
        self.reply = ""
        self.texts: list[str] = []
        self.step_tokens = 0
        self.step_cached = 0
        self.step_usage = TokenUsage()
        self.last: dict[str, Any] | None = None
        self.denials = 0
        self.denial_reasons: list[tuple[str, str]] = []
        self.exec_runs = 0
        self.exec_failures = 0
        self._tools: dict[Any, str] = {}

    def feed(self, ev: dict[str, Any]) -> list[dict[str, Any]]:
        """Fold one event; return engine notifications (`session`, `denied`)."""
        notes: list[dict[str, Any]] = []
        kind = ev.get("event")
        self._note_model(ev.get(kind) if isinstance(kind, str) else None)
        if kind == "init":
            sid = ev.get("conversation_id")
            if sid and not self.session_id:
                self.session_id = str(sid)
                notes.append({"type": "session", "session_id": self.session_id})
        elif kind == "step_update":
            su: dict[str, Any] = ev.get("step_update") or {}
            sid = su.get("conversation_id")
            if sid and not self.session_id:
                self.session_id = str(sid)
                notes.append({"type": "session", "session_id": self.session_id})
            stype = su.get("step_type")
            state = su.get("state")
            if stype == "agent_response":
                if su.get("text_delta"):
                    self.reply += str(su["text_delta"])
                if state == "DONE" and su.get("usage"):
                    self.step_tokens += agy_tokens_of(su["usage"])
                    self.step_cached += int(su["usage"].get("cache_read_tokens") or 0)
                    step = agy_usage_of(su["usage"])
                    self.step_usage = TokenUsage(
                        **{k: getattr(self.step_usage, k) + getattr(step, k) for k in TokenUsage.model_fields}
                    )
            elif stype == "tool":
                idx = su.get("step_index")
                tool_info: dict[str, Any] = su.get("tool_info") or {}
                name = str(su.get("tool_name") or tool_info.get("name") or self._tools.get(idx) or "")
                if state == "ACTIVE":
                    self._tools[idx] = name
                elif state in {"DONE", "ERROR"}:
                    self._tools.pop(idx, None)
                    error = tool_info.get("error") if state == "ERROR" else None
                    if name in BASH_TOOLS:
                        res = parse_agy_command_output(tool_info.get("output"), error)
                    elif error:
                        res = parse_agy_command_output("", error)
                    else:
                        res = None
                    if res is not None and res.kind == "denied_by_hook":
                        self.denials += 1
                        self.denial_reasons.append((name or "tool", res.reason))
                        notes.append({"type": "denied", "tool": name or "tool", "reason": res.reason})
                    elif name in BASH_TOOLS and res is not None:
                        self.exec_runs += 1
                        if res.kind == "failed":
                            self.exec_failures += 1
        elif kind == "result":
            r: dict[str, Any] = ev.get("result") or {}
            self.last = r
            sid = r.get("conversation_id")
            if sid and not self.session_id:
                self.session_id = str(sid)
                notes.append({"type": "session", "session_id": self.session_id})
            text = str(r.get("response") or "").strip() or self.reply.strip()
            if text:
                self.texts.append(text)
            self.reply = ""
        return notes

    def _note_model(self, body: Any) -> None:
        """Keep the latest model agy reports: the `init` event's, or a later event's."""
        if isinstance(body, dict) and body.get("model"):
            self.model = str(body["model"])

    def result(
        self,
        *,
        returncode: int = 0,
        stderr: str = "",
        prior_tokens: int = 0,
        prior_cached_tokens: int = 0,
        prior_usage: TokenUsage | None = None,
    ) -> SessionResult:
        """The session so far as a `SessionResult` of this attempt; `prior_*` are the totals of the
        conversation's earlier attempts."""
        last = self.last
        texts = list(self.texts)
        if not texts and self.reply.strip():
            texts.append(self.reply.strip())
        text = "\n".join(texts).strip()
        if last is not None:
            # the result's figures are the conversation's totals, the steps' this attempt's own
            total = max(agy_tokens_of(last.get("usage")) - prior_tokens, self.step_tokens)
            reported_cached = int((last.get("usage") or {}).get("cache_read_tokens") or 0)
            cached = max(reported_cached - prior_cached_tokens, self.step_cached)
            # a journal can hold a split that misses some of the journaled tokens
            split = prior_usage
            if split is not None and split.input + split.cache_read + split.output < prior_tokens:
                split = None
            if split is not None:
                usage = _larger(_less(agy_usage_of(last.get("usage")), split), self.step_usage)
            elif prior_tokens or prior_cached_tokens:
                usage = self.step_usage  # no split to subtract: only the steps' is this attempt's own
            else:
                usage = _larger(agy_usage_of(last.get("usage")), self.step_usage)
            is_error = str(last.get("status") or "") in FAILED_STATUS or bool(last.get("error"))
            error = str(last.get("error") or last.get("status")) if is_error else None
        else:
            total, cached = self.step_tokens, self.step_cached
            usage = self.step_usage
            is_error = True
            error = stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {returncode}"
        ok = last is not None and not is_error and returncode == 0
        end_kind = "ok"
        if not ok:
            if LIMIT_TEXT.search(f"{error or ''}\n{stderr}"):  # agy's own report, never the answer
                end_kind = "limit"
            elif ended_by_cancel(returncode):
                end_kind = "cancelled"
            elif last is None and returncode == 0:
                end_kind = "connection"
            else:
                end_kind = "error"
        resume_failed = last is None and returncode != 0 and bool(NO_SESSION.search(f"{stderr}\n{text}"))
        return SessionResult(
            ok=ok,
            session_id=self.session_id,
            text=text,
            end_kind=end_kind,  # type: ignore[arg-type]
            tokens=total,
            cached_tokens=cached,
            cost_usd=None,  # agy reports tokens only; dopflow may estimate a cost from `usage`
            usage=usage,
            denials=self.denials,
            error=None if ok else (error or "error"),
            resume_failed=resume_failed,
            exec_runs=self.exec_runs,
            exec_failures=self.exec_failures,
            model=self.model,
        )


def summarize_agy_stream(
    lines: list[str],
    *,
    returncode: int = 0,
    stderr: str = "",
    prior_tokens: int = 0,
    prior_cached_tokens: int = 0,
    prior_usage: TokenUsage | None = None,
) -> SessionResult:
    summary = AgyStreamSummary()
    for line in lines:
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(ev, dict):
            summary.feed(ev)
    return summary.result(
        returncode=returncode,
        stderr=stderr,
        prior_tokens=prior_tokens,
        prior_cached_tokens=prior_cached_tokens,
        prior_usage=prior_usage,
    )


def agy_session_stats(lines: Sequence[str]) -> SessionStats | None:
    """Tokens, usage, model and duration of an agy `stream-json` log; None when the lines hold no
    agy session. agy reports no dollar cost, so `cost_usd` stays None.

    The log of a resumed conversation (`num_turns` above 1) holds the sum of its steps: its result
    event counts the earlier attempts too."""
    summary = AgyStreamSummary()
    for line in lines:
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(ev, dict) and ev.get("event") in {"init", "step_update", "result"}:
            summary.feed(ev)
    if summary.last is None and summary.step_tokens == 0:
        return None
    res = summary.result()
    if summary.last is not None and (summary.last.get("num_turns") or 0) > 1:
        res = res.model_copy(update={"tokens": summary.step_tokens, "usage": summary.step_usage})
    duration_ms: int | None = None
    if summary.last is not None and isinstance(summary.last.get("duration_seconds"), int | float):
        duration_ms = int(float(summary.last["duration_seconds"]) * 1000)
    return SessionStats(
        duration_ms=duration_ms,
        tokens=res.tokens,
        cost_usd=None,
        model=res.model,
        usage=res.usage if res.tokens else None,
    )


# ------------------------------------------------------------------ session log reading

_TOOL_INPUT_KEYS = ("CommandLine", "Path", "Query", "Pattern", "Url", "Prompt")


def _tool_input(params: Any, cwd: str) -> str:
    """The main parameter of a tool call (a path under `cwd` relative to it, with the line range it
    reads), or all parameters as JSON."""
    if not isinstance(params, dict) or not params:
        return ""
    for key in _TOOL_INPUT_KEYS:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            value = value.removeprefix(f"{cwd}/") if cwd else value
            if params.get("StartLine") is not None:
                return f"{value}:{params['StartLine']}-{params.get('EndLine') or ''}"
            return value
    return json.dumps(params, ensure_ascii=False, indent=2)


def read_agy_log(lines: Sequence[str]) -> list[LogStep]:
    """The steps of an agy `stream-json` session log: session starts, assistant text joined from its
    deltas, tool calls with their output, and how each session ended."""
    steps: list[LogStep] = []
    open_steps: dict[Any, LogStep] = {}
    cwd = ""
    for line in lines:
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("event")
        if kind == "init":
            init = ev.get("init") or {}
            cwd = str(init.get("cwd") or "")
            steps.append(LogStep(kind="session", title=str(init.get("model") or "model unknown")))
            open_steps = {}
        elif kind == "step_update":
            su: dict[str, Any] = ev.get("step_update") or {}
            idx, stype = su.get("step_index"), su.get("step_type")
            if stype == "agent_response" and su.get("text_delta"):
                step = open_steps.get(idx)
                if step is None:
                    step = open_steps[idx] = LogStep(kind="text")
                    steps.append(step)
                step.text += str(su["text_delta"])
            elif stype == "tool":
                info: dict[str, Any] = su.get("tool_info") or {}
                step = open_steps.get(idx)
                if step is None:
                    name = str(su.get("tool_name") or info.get("name") or "tool")
                    step = open_steps[idx] = LogStep(kind="tool", title=name)
                    steps.append(step)
                step.text = _tool_input(info.get("parameters"), cwd) or step.text
                if su.get("state") in {"DONE", "ERROR"}:
                    error = info.get("error") if su["state"] == "ERROR" else None
                    if step.title in BASH_TOOLS or error:
                        res = parse_agy_command_output(info.get("output"), error)
                        step.output, step.failed = res.body or res.reason, res.kind != "ok"
                    else:
                        step.output, step.failed = str(info.get("output") or ""), su["state"] == "ERROR"
        elif kind == "result":
            r: dict[str, Any] = ev.get("result") or {}
            status = str(r.get("status") or "")
            title = status.lower() or "ended"
            if r.get("num_turns") is not None:
                title += f" · {r['num_turns']} turns"
            texts = [s.text for s in open_steps.values() if s.kind == "text"]
            text = str(r.get("error") or "") or ("" if texts else str(r.get("response") or ""))
            failed = status in FAILED_STATUS or bool(r.get("error"))
            steps.append(LogStep(kind="result", title=title, text=text.strip(), failed=failed))
    return steps


# ------------------------------------------------------------------ adapter


def gemini_config_dir(env: dict[str, str] | None = None) -> Path:
    src = env if env is not None else dict(os.environ)
    if src.get("GEMINI_CONFIG_DIR"):
        return Path(src["GEMINI_CONFIG_DIR"])
    return Path.home() / ".gemini" / "config"


def remove_stale_agy_hook(config_dir: Path) -> None:
    """Remove the `"dopflow"` key from `hooks.json`, keeping every other key.

    A missing file, an unreadable file or a file without the key stays untouched.
    The cleanup is best-effort: a failed write never fails a run.
    """
    path = (config_dir / "hooks.json").resolve()
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(current, dict) or HOOKS_KEY not in current:
        return
    del current[HOOKS_KEY]
    tmp = path.with_suffix(f".json.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)


def model_fixes_effort(model: str | None) -> bool:
    """Whether an agy model name fixes the thinking effort: an `orchestrator` model, or one that
    ends in `-low`, `-medium`, `-high`, `-xhigh` or `-max`; agy then gets no `--effort`."""
    return not model or bool(_FIXED_EFFORT.search(model))


def agy_args(*, prompt: str | None, model: str, effort: str | None, resume: str | None) -> list[str]:
    """The agy CLI arguments of a session. Without a `prompt`, agy reads it from stdin as an
    `agy_input` line."""
    eff = effort if effort and not model_fixes_effort(model) else None
    return [
        *(["--input-format", "stream-json"] if prompt is None else ["-p", prompt]),
        "--model", model,
        *(["--effort", eff] if eff else []),
        *(["--conversation", resume] if resume else []),
        "--output-format", "stream-json",
        "--dangerously-skip-permissions",
    ]


def agy_input(prompt: str) -> str:
    """The stdin line of `--input-format stream-json` that sends `prompt` as one user message."""
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"


class AgyHarness:
    """`RunnerAdapter` for the Antigravity CLI (solo: no subagents)."""

    name = "agy"
    contract_version = "4.15"  # dopflow.plugin contract this adapter is built against
    # attempts of a resumed session journaled under an older contract hold the conversation's totals
    resumed_usage_since = "4.14"
    supports_subagents = False
    applies_sandbox = True
    withholds_credentials = True
    default_model = "gemini-4-neon-medium"

    def __init__(
        self,
        *,
        bin: str = "agy",
        spawner: ProcessSpawner | None = None,
        usage_reader: AgyUsageReader | None = None,
        config_dir: Path | None = None,
    ) -> None:
        self.bin = bin
        self.spawner: ProcessSpawner = spawner or default_process_spawner
        self.usage_reader = usage_reader
        self.config_dir = config_dir

    def read_log(self, lines: Sequence[str]) -> list[LogStep]:
        """`LogReader`: the steps of the session log (`read_agy_log`)."""
        return read_agy_log(lines)

    def read_session_stats(self, lines: Sequence[str]) -> SessionStats | None:
        """`SessionStatsReader`: what the session log says the session took (`agy_session_stats`)."""
        return agy_session_stats(lines)

    def fixes_effort(self, model: str) -> bool:
        return model_fixes_effort(model)

    def default_effort(self, tier: str | None) -> str | None:
        return tier_effort(tier)

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        remove_stale_agy_hook(self.config_dir or gemini_config_dir())
        env = dict(req.env)
        # a prompt too large for an argument goes to stdin
        piped = not fits_one_argument(req.prompt)
        argv = [
            self.bin,
            *agy_args(
                prompt=None if piped else req.prompt,
                model=req.model,
                effort=req.effort,
                resume=req.resume_session_id,
            ),
        ]
        live = AgyStreamSummary()
        log_fh = None
        if req.log_path is not None:
            req.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = req.log_path.open("a", encoding="utf-8")

        def on_line(line: str) -> None:
            if log_fh is not None:
                log_fh.write(line + "\n")
                log_fh.flush()
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                return
            if not isinstance(ev, dict):
                return
            for note in live.feed(ev):
                if on_event is not None:
                    on_event(note)

        try:
            proc = await self.spawner(
                req.confined(argv),
                cwd=req.cwd,
                env=env,
                on_line=on_line,
                withhold_credentials=req.withheld_credentials,
                **({"stdin": agy_input(req.prompt)} if piped else {}),
            )
        finally:
            if log_fh is not None:
                log_fh.close()
        return summarize_agy_stream(
            proc.lines,
            returncode=proc.returncode,
            stderr=proc.stderr,
            prior_tokens=req.prior_tokens,
            prior_cached_tokens=req.prior_cached_tokens,
            prior_usage=req.prior_usage,
        )

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        """The window of `bucket` in `agy usage`; None without a bucket: agy's report has no
        window that stands for the whole account.

        Raises:
            UsageUnreadable: `agy usage` failed or its answer is not recognised (`AgyUsageReader`).
        """
        if not bucket:
            return None
        reader = self.usage_reader or AgyUsageReader()
        self.usage_reader = reader
        return reader.read(bucket)
