"""Claude Code harness adapter (`claude -p … --output-format stream-json`).

Claude Code's `Bash` tool cuts a call after 120 s when it carries no `timeout` input, which is too
short for a project's gate. The per-session settings env raises that default to `bash_timeout_ms`
(`BASH_DEFAULT_TIMEOUT_MS`, 10 min) and caps a call that asks for more with a `timeout` input at
`max_bash_timeout_ms` (`BASH_MAX_TIMEOUT_MS`, 30 min). At its timeout a call returns to the agent and
Claude Code moves the command to the background, where it runs on until it ends or Claude Code stops it.

The settings files and hooks the routed account names in policy.yaml (`SessionRequest.settings_files`,
`SessionRequest.hooks`) are merged into those settings in that order (`merge_settings`); without
them the session's settings carry no hooks.

A failed session counts as an account limit only on a signal of Claude Code's own: a rejected
`rate_limit_event`, or one of its limit messages (`LIMIT_MESSAGE`) starting an error message, the
result of a failed session or a stderr line. The model's answer is no such signal.

A prompt too large for one argument (`fits_one_argument`) reaches `claude -p` on stdin.

Claude reports an account's rate windows inside a session's stream (`rate_limit_event`). Before a
session has reported one, `read_usage` asks Claude Code's `/usage` command, which answers without a
model call (`dopflow_claude.usage`), and caches the answer for `USAGE_CACHE_SECONDS`.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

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
)
from dopflow_claude.usage import (
    ClaudeUsageReader,
    UsageProbe,
    default_usage_probe,
)

DEFAULT_BASH_TIMEOUT_MS = 600_000
"""Bash timeout of a call without a `timeout` input (claude cuts at 120 s otherwise)."""

MAX_BASH_TIMEOUT_MS = 1_800_000
"""Longest Bash timeout a call can ask for with a `timeout` input."""

LIMIT_MESSAGE = re.compile(
    r"(?:API Error:\s*)?(?:"
    r"You['’]ve hit your [\w'’ -]{0,40}?(?:limit|budget)\b"  # plan windows and spend limits
    r"|Credit balance (?:is )?too low"
    r"|Usage credits ran out|Out of usage credits"
    r"|spend limit reached|This request exceeds your group['’]s budget"  # gateway spend caps
    r")",
    re.IGNORECASE,
)
"""The start of each account limit message Claude Code documents. Context limits, server
throttling and overload are no account limit."""
NO_SESSION = re.compile(
    r"no conversation found|session.{0,40}not found|invalid session|unknown session", re.IGNORECASE
)


# ------------------------------------------------------------------ stream parsing
#
# The stream is the runner's own format: a line or field that is not what dopflow expects is skipped,
# so it never ends the session.


def _event(line: str) -> dict[str, Any] | None:
    try:
        ev = json.loads(line)
    except (TypeError, ValueError, RecursionError):
        return None
    return ev if isinstance(ev, dict) else None


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _array(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _count(value: Any) -> int:
    return int(_number(value) or 0)


def _reset(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def rate_window_of(ev: dict[str, Any]) -> RateWindow | None:
    """Normalize a `rate_limit_event` into a `RateWindow`."""
    if ev.get("type") != "rate_limit_event":
        return None
    info = _object(ev.get("rate_limit_info"))
    if not info:
        return None
    windows = _object(info.get("unifiedWindows"))
    five = _object(windows.get("five_hour") or (info if info.get("rateLimitType") == "five_hour" else None))
    seven = _object(windows.get("seven_day") or (info if info.get("rateLimitType") == "seven_day" else None))
    status = str(info.get("status") or "allowed")
    if status not in {"allowed", "allowed_warning", "rejected"}:
        status = "rejected"
    five_resets = five.get("resetsAt") or (info.get("resetsAt") if five else None)
    seven_resets = seven.get("resetsAt") or (info.get("resetsAt") if seven else None)
    other_reset = _reset(info.get("resetsAt"))
    if info.get("rateLimitType") not in ("five_hour", "seven_day") and other_reset:
        # A window of another type (`seven_day_opus`, `overage`, ...) has no field of its own: its
        # reset stands as the 7 d one, and alone when it is the window that rejects.
        if status == "rejected":
            five_resets, seven_resets = None, other_reset
        else:
            seven_resets = seven_resets or other_reset
    return RateWindow(
        status=status,  # type: ignore[arg-type]
        five_hour_util=_number(five.get("utilization")),
        five_hour_resets_at=_reset(five_resets),
        seven_day_util=_number(seven.get("utilization")),
        seven_day_resets_at=_reset(seven_resets),
    )


def _usage_total(u: dict[str, Any]) -> int:
    return (
        _count(u.get("input_tokens"))
        + _count(u.get("output_tokens"))
        + _count(u.get("cache_read_input_tokens"))
        + _count(u.get("cache_creation_input_tokens"))
    )


def _is_limit_message(messages: Sequence[str]) -> bool:
    return any(LIMIT_MESSAGE.match(m.strip()) for m in messages)


def summarize_claude_stream(
    lines: list[str],
    *,
    returncode: int = 0,
    stderr: str = "",
    prior_tokens: int = 0,
    prior_cached_tokens: int = 0,
    prior_cost_usd: float = 0.0,
    prior_usage: TokenUsage | None = None,
) -> SessionResult:
    """Fold a Claude `stream-json` transcript into a `SessionResult`.

    The result event's figures are cumulative for the whole (resumed) session; the `prior_*` totals of
    earlier attempts are subtracted so the result holds this attempt's delta. The last result event wins.
    """
    session_id: str | None = None
    rate: RateWindow | None = None
    last: dict[str, Any] | None = None
    messages: dict[str, dict[str, Any]] = {}
    texts: list[str] = []
    errors: list[str] = []  # Claude Code's own error messages
    denials = 0
    bash_ids: set[str] = set()
    exec_runs = 0
    exec_failures = 0

    model: str | None = None
    for line in lines:
        ev = _event(line)
        if ev is None:
            continue
        if ev.get("session_id") and not session_id:
            session_id = str(ev["session_id"])
        if ev.get("type") == "system" and ev.get("subtype") == "init" and ev.get("model"):
            model = str(ev["model"])
        if ev.get("type") == "rate_limit_event":
            rate = rate_window_of(ev) or rate
        if ev.get("type") == "assistant":
            msg = _object(ev.get("message"))
            if _object(msg.get("usage")):
                messages[str(msg.get("id") or f"n{len(messages)}")] = msg["usage"]
            if ev.get("error"):
                errors.append(_content_text(msg.get("content")))
            for block in _array(msg.get("content")):
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Bash":
                    bash_ids.add(str(block.get("id")))
                    exec_runs += 1
        if ev.get("type") == "user":
            for block in _array(_object(ev.get("message")).get("content")):
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("is_error")
                    and str(block.get("tool_use_id")) in bash_ids
                ):
                    content = json.dumps(block.get("content"))
                    if not re.search(r"hook|denied|permission", content, re.IGNORECASE):
                        exec_failures += 1
        if ev.get("type") == "result":
            last = ev
            denials += len(_array(ev.get("permission_denials")))
            if ev.get("result"):
                texts.append(str(ev["result"]))

    tokens = 0
    cached = 0
    cost: float | None = None
    usage: TokenUsage | None = None
    is_error = False
    error: str | None = None
    if last is not None:
        model_usage = _object(last.get("modelUsage"))
        if model_usage:
            in_tok = out_tok = cache_r = cache_w = 0
            for u in map(_object, model_usage.values()):
                in_tok += _count(u.get("inputTokens"))
                out_tok += _count(u.get("outputTokens"))
                cache_r += _count(u.get("cacheReadInputTokens"))
                cache_w += _count(u.get("cacheCreationInputTokens"))
            tokens = in_tok + out_tok + cache_r + cache_w
            cached = cache_r
            usage = TokenUsage(input=in_tok, output=out_tok, cache_read=cache_r, cache_write=cache_w)
        elif _object(last.get("usage")):
            u = _object(last.get("usage"))
            in_tok = _count(u.get("input_tokens"))
            out_tok = _count(u.get("output_tokens"))
            cache_r = _count(u.get("cache_read_input_tokens"))
            cache_w = _count(u.get("cache_creation_input_tokens"))
            tokens = _usage_total(u)
            cached = cache_r
            usage = TokenUsage(input=in_tok, output=out_tok, cache_read=cache_r, cache_write=cache_w)
        cost = max(0.0, (_number(last.get("total_cost_usd")) or 0.0) - prior_cost_usd)
        tokens = max(0, tokens - prior_tokens)
        cached = max(0, cached - prior_cached_tokens)
        if usage is not None and prior_usage is not None:
            usage = TokenUsage(
                input=max(0, usage.input - prior_usage.input),
                output=max(0, usage.output - prior_usage.output),
                thinking=max(0, usage.thinking - prior_usage.thinking),
                cache_read=max(0, usage.cache_read - prior_usage.cache_read),
                cache_write=max(0, usage.cache_write - prior_usage.cache_write),
            )
        elif prior_tokens > 0 or prior_cached_tokens > 0:
            # Resumed a legacy session whose prior attempts journaled totals without a usage split:
            # omit usage rather than recording the cumulative figure as this attempt's delta.
            usage = None
        is_error = bool(last.get("is_error"))
        if is_error:
            error = str(last.get("subtype") or "error")
    elif messages:
        in_tok = sum(_count(u.get("input_tokens")) for u in messages.values())
        out_tok = sum(_count(u.get("output_tokens")) for u in messages.values())
        cache_r = sum(_count(u.get("cache_read_input_tokens")) for u in messages.values())
        cache_w = sum(_count(u.get("cache_creation_input_tokens")) for u in messages.values())
        tokens = sum(_usage_total(u) for u in messages.values())
        cached = cache_r
        usage = TokenUsage(input=in_tok, output=out_tok, cache_read=cache_r, cache_write=cache_w)

    text = "\n".join(texts).strip()
    resume_failed = last is None and returncode != 0 and bool(NO_SESSION.search(f"{stderr}\n{text}"))
    end_kind = "ok"
    ok = last is not None and not is_error and returncode == 0
    if not ok:
        if last is not None and is_error:
            errors.append(str(last.get("result") or ""))
        errors.extend(stderr.splitlines())
        if _is_limit_message(errors) or (rate is not None and rate.status == "rejected"):
            end_kind = "limit"
        elif ended_by_cancel(returncode):
            end_kind = "cancelled"
            error = error or f"runner stopped by a signal (exit {returncode})"
        elif last is None:
            end_kind = "connection" if returncode == 0 else "error"
            error = error or (stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {returncode}")
        else:
            end_kind = "error"
    return SessionResult(
        ok=ok,
        session_id=session_id,
        text=text,
        end_kind=end_kind,  # type: ignore[arg-type]
        tokens=tokens,
        cached_tokens=cached,
        cost_usd=cost,
        usage=usage,
        denials=denials,
        error=None if ok else (error or "error"),
        resume_failed=resume_failed,
        rate=rate,
        exec_runs=exec_runs,
        exec_failures=exec_failures,
        model=model,
    )


# ------------------------------------------------------------------ session log decoding

_TOOL_INPUT_KEYS = ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt", "skill")


def _first_line(text: str) -> str:
    return next((ln.strip() for ln in text.splitlines() if ln.strip()), "")


def _tool_call(block: dict[str, Any]) -> str:
    name = str(block.get("name") or "tool")
    tool_input = block.get("input")
    if isinstance(tool_input, dict):
        for key in _TOOL_INPUT_KEYS:
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return f"{name}: {_first_line(value)}"
        if tool_input:
            return f"{name}: {json.dumps(tool_input, ensure_ascii=False)}"
    return name


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return _first_line(content)
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip():
                return _first_line(part["text"])
    return ""


def decode_claude_log_line(line: str) -> str | None:
    """One readable line for a line of a claude `stream-json` session log, None to skip it.

    Shows the session start with its model, each tool call with its main input, the first line of
    assistant text, failed tool results and the final result; skips thinking, rate and other events.
    """
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(ev, dict):
        return None
    kind = ev.get("type")
    if kind == "system" and ev.get("subtype") == "init":
        return f"session started · {ev.get('model') or 'model unknown'}"
    if kind == "assistant":
        parts: list[str] = []
        for block in (ev.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                parts.append(_tool_call(block))
            elif block.get("type") == "text" and (text := _first_line(str(block.get("text") or ""))):
                parts.append(text)
        return " · ".join(parts) or None
    if kind == "user":
        errors = [
            _result_text(block.get("content"))
            for block in (ev.get("message") or {}).get("content") or []
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error")
        ]
        return " · ".join(f"tool error: {e}" if e else "tool error" for e in errors) or None
    if kind == "result":
        text = f"result {ev.get('subtype') or ('error' if ev.get('is_error') else 'success')}"
        if ev.get("num_turns") is not None:
            text += f" · {ev['num_turns']} turns"
        if first := _first_line(str(ev.get("result") or "")):
            text += f" · {first}"
        return text
    return None


def _tool_input(block: dict[str, Any], cwd: str) -> str:
    """The whole main input of a tool call, a path under `cwd` relative to it, or all of its input
    as JSON."""
    tool_input = block.get("input")
    if not isinstance(tool_input, dict) or not tool_input:
        return ""
    for key in _TOOL_INPUT_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.removeprefix(f"{cwd}/") if cwd else value
    return json.dumps(tool_input, ensure_ascii=False, indent=2)


def _content_text(content: Any) -> str:
    """The text of a tool result: a string, or the text parts of a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p["text"]) for p in content if isinstance(p, dict) and p.get("text"))
    return ""


def _epoch_ms(stamp: Any) -> int | None:
    try:
        return int(datetime.fromisoformat(str(stamp)).timestamp() * 1000)
    except ValueError:
        return None


def claude_session_stats(lines: Sequence[str]) -> SessionStats | None:
    """Duration, tokens and cost of a Claude session log; None when the lines hold no Claude session.

    A `stream-json` log (`claude -p`) ends each invocation with a result event: its `duration_ms`
    values add up, and the last one's `total_cost_usd` and token figures cover the whole session. An
    interactive Claude Code transcript has no result event and reports no dollar cost: its tokens
    are the usage of each assistant message, counted once per message id, its duration runs from its
    first to its last timestamp, and its cost stays None."""
    results: list[dict[str, Any]] = []
    stamps: list[int] = []
    model: str | None = None
    for line in lines:
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "result":
            results.append(ev)
        if ev.get("type") == "assistant" and (ev.get("message") or {}).get("model"):
            model = str(ev["message"]["model"])
        if (ms := _epoch_ms(ev["timestamp"]) if ev.get("timestamp") else None) is not None:
            stamps.append(ms)
    summary = summarize_claude_stream(list(lines))
    if not results and summary.tokens == 0:
        return None
    if results:
        durations = [int(r["duration_ms"]) for r in results if isinstance(r.get("duration_ms"), int)]
        duration = sum(durations) if durations else None
        cost = summary.cost_usd if any("total_cost_usd" in r for r in results) else None
    else:
        duration = max(stamps) - min(stamps) if len(stamps) > 1 else None
        cost = None
    return SessionStats(
        duration_ms=duration,
        tokens=summary.tokens,
        cost_usd=cost,
        model=summary.model or model,
        usage=summary.usage,
    )


def read_claude_log(lines: Sequence[str]) -> list[LogStep]:
    """The steps of a claude `stream-json` session log: session starts, assistant text, tool calls
    with their results, and how each session ended. Skips thinking, rate and progress events.
    A step of a subagent names it in its title."""
    steps: list[LogStep] = []
    calls: dict[str, LogStep] = {}
    last_text = cwd = ""
    for line in lines:
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        by = " (subagent)" if ev.get("parent_tool_use_id") else ""
        if kind == "system" and ev.get("subtype") == "init":
            cwd = str(ev.get("cwd") or "")
            steps.append(LogStep(kind="session", title=str(ev.get("model") or "model unknown")))
        elif kind in ("assistant", "user"):
            content = (ev.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "text":
                    if text := str(block.get("text") or "").strip():
                        steps.append(LogStep(kind="text", title=by.strip(" ()"), text=text))
                        last_text = text
                elif kind == "assistant" and block.get("type") == "tool_use":
                    name = str(block.get("name") or "tool")
                    step = LogStep(kind="tool", title=name + by, text=_tool_input(block, cwd))
                    steps.append(step)
                    calls[str(block.get("id"))] = step
                elif block.get("type") == "tool_result":
                    call = calls.get(str(block.get("tool_use_id")))
                    if call is not None:
                        call.output = _content_text(block.get("content"))
                        call.failed = bool(block.get("is_error"))
        elif kind == "result":
            failed = bool(ev.get("is_error"))
            title = str(ev.get("subtype") or ("error" if failed else "success"))
            if ev.get("num_turns") is not None:
                title += f" · {ev['num_turns']} turns"
            text = str(ev.get("result") or "").strip()
            steps.append(
                LogStep(kind="result", title=title, text="" if text == last_text else text, failed=failed)
            )
    return steps


# ------------------------------------------------------------------ adapter


def build_settings(*, bash_timeout_ms: int, max_bash_timeout_ms: int) -> dict[str, Any]:
    """Per-session settings: tools allowed, headless bg waits, Bash default and maximum timeout."""
    return {
        "permissions": {
            "allow": [
                "Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "Read", "Glob", "Grep",
                "Agent", "Task", "Skill", "WebFetch", "WebSearch", "TodoWrite", "Monitor",
            ]
        },
        "env": {
            "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0",
            "BASH_DEFAULT_TIMEOUT_MS": str(bash_timeout_ms),
            "BASH_MAX_TIMEOUT_MS": str(max_bash_timeout_ms),
        },
    }


def merge_settings(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """`extra` merged into a copy of `base`: mappings merge key by key, a list gains the items of
    `extra`'s list it does not hold yet, and any other value of `extra` replaces `base`'s."""
    merged = dict(base)
    for key, value in extra.items():
        old = merged.get(key)
        if isinstance(old, dict) and isinstance(value, dict):
            merged[key] = merge_settings(old, value)
        elif isinstance(old, list) and isinstance(value, list):
            merged[key] = [*old, *(item for item in value if item not in old)]
        else:
            merged[key] = value
    return merged


def _read_settings_file(path: Path) -> dict[str, Any]:
    """The JSON object in the settings file at `path`; ValueError when it is unreadable or no object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"settings file {path} cannot be read as JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"settings file {path} holds no JSON object")  # noqa: TRY004 - bad file content
    return data


_EFFORT_SUFFIX = re.compile(r"^(?P<model>.+)-(?P<effort>low|medium|high|xhigh|max)$")


def split_effort(model: str) -> tuple[str, str | None]:
    """Split a claude model name into the `--model` and the `--effort` it runs with: a name ending
    in `-low`, `-medium`, `-high`, `-xhigh` or `-max` runs as the rest at that effort; any other
    name runs as it is, with no effort of its own."""
    m = _EFFORT_SUFFIX.match(model)
    return (m["model"], m["effort"]) if m else (model, None)


def claude_args(
    *, prompt: str | None, model: str, effort: str | None, settings_path: Path, resume: str | None
) -> list[str]:
    """The claude CLI arguments of a session; an effort suffix of `model` wins over `effort`.
    Without a `prompt`, claude reads it from stdin."""
    model, fixed = split_effort(model)
    effort = fixed or effort
    return [
        *(["--resume", resume] if resume else []),
        "-p",
        *([] if prompt is None else [prompt]),
        "--model", model,
        *(["--effort", effort] if effort else []),
        "--permission-mode", "dontAsk",
        "--settings", str(settings_path),
        "--setting-sources", "project",
        "--strict-mcp-config",
        "--output-format", "stream-json",
        "--verbose",
    ]


class ClaudeHarness:
    """`RunnerAdapter` for Claude Code."""

    name = "claude"
    contract_version = "4.14"  # dopflow.plugin contract this adapter is built against
    supports_subagents = True
    applies_sandbox = True
    withholds_credentials = True
    merges_settings = True
    default_model = "opus"

    def __init__(
        self,
        *,
        bin: str = "claude",
        spawner: ProcessSpawner | None = None,
        bash_timeout_ms: int = DEFAULT_BASH_TIMEOUT_MS,
        max_bash_timeout_ms: int = MAX_BASH_TIMEOUT_MS,
        usage_probe: UsageProbe | None = None,
    ) -> None:
        self.bin = bin
        self.usage_probe = usage_probe
        self.usage_reader: ClaudeUsageReader | None = None
        self.spawner: ProcessSpawner = spawner or default_process_spawner
        self.bash_timeout_ms = bash_timeout_ms
        self.max_bash_timeout_ms = max_bash_timeout_ms

    def fixes_effort(self, model: str) -> bool:
        """A model name with an effort suffix (`claude-opus-5-5-high`) fixes the effort."""
        return split_effort(model)[1] is not None

    def split_effort(self, model: str) -> tuple[str, str | None]:
        return split_effort(model)

    def default_effort(self, tier: str | None) -> str | None:
        """No effort follows from the tier: a model name without suffix runs at the CLI default."""
        return None

    def prepare(self, req: SessionRequest) -> tuple[Path, dict[str, str]]:
        """Write the session's settings file; return `(settings_path, env)`. Raises ValueError when
        one of `req.settings_files` cannot be read as a JSON object."""
        art = (req.artifacts_dir or (req.cwd / ".dopflow")).resolve()
        art.mkdir(parents=True, exist_ok=True)
        settings_path = art / f"claude-settings-{req.name}.json"
        settings = build_settings(
            bash_timeout_ms=self.bash_timeout_ms, max_bash_timeout_ms=self.max_bash_timeout_ms
        )
        for file in req.settings_files:
            settings = merge_settings(settings, _read_settings_file(file))
        if req.hooks:
            settings = merge_settings(settings, {"hooks": req.hooks})
        tmp = settings_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
        tmp.replace(settings_path)
        return settings_path, dict(req.env)

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        try:
            settings_path, env = self.prepare(req)
        except ValueError as exc:
            return SessionResult(ok=False, end_kind="error", error=str(exc))
        # a prompt too large for an argument goes to stdin
        piped = not fits_one_argument(req.prompt)
        argv = [
            self.bin,
            *claude_args(
                prompt=None if piped else req.prompt,
                model=req.model,
                effort=req.effort,
                settings_path=settings_path,
                resume=req.resume_session_id,
            ),
        ]
        seen_session: list[str] = []
        log_fh = None
        if req.log_path is not None:
            req.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = req.log_path.open("a", encoding="utf-8")

        def on_line(line: str) -> None:
            if log_fh is not None:
                log_fh.write(line + "\n")
                log_fh.flush()
            if on_event is None or ('"session_id"' not in line and '"rate_limit_event"' not in line):
                return
            ev = _event(line)
            if ev is None:
                return
            sid = ev.get("session_id")
            if sid and not seen_session:
                seen_session.append(str(sid))
                on_event({"type": "session", "session_id": str(sid)})
            if (rate := rate_window_of(ev)) is not None:
                on_event({"type": "rate", "rate": rate.model_dump()})
            if ev.get("type") == "result":
                for d in map(_object, _array(ev.get("permission_denials"))):
                    on_event(
                        {
                            "type": "denied",
                            "tool": str(d.get("tool_name") or "tool"),
                            "reason": str(d.get("reason") or d.get("tool_input") or "denied_by_hook"),
                        }
                    )

        try:
            proc = await self.spawner(
                req.confined(argv),
                cwd=req.cwd,
                env=env,
                on_line=on_line,
                withhold_credentials=req.withheld_credentials,
                **({"stdin": req.prompt} if piped else {}),
            )
        finally:
            if log_fh is not None:
                log_fh.close()
        return summarize_claude_stream(
            proc.lines,
            returncode=proc.returncode,
            stderr=proc.stderr,
            prior_tokens=req.prior_tokens,
            prior_cached_tokens=req.prior_cached_tokens,
            prior_cost_usd=req.prior_cost_usd,
            prior_usage=req.prior_usage,
        )

    def decode_log_line(self, line: str) -> str | None:
        """`LogDecoder`: one readable line per step of the session log (`decode_claude_log_line`)."""
        return decode_claude_log_line(line)

    def read_log(self, lines: Sequence[str]) -> list[LogStep]:
        """`LogReader`: the steps of the session log (`read_claude_log`)."""
        return read_claude_log(lines)

    def read_session_stats(self, lines: Sequence[str]) -> SessionStats | None:
        """`SessionStatsReader`: what the session log says the session took (`claude_session_stats`)."""
        return claude_session_stats(lines)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        """The account's 5 h and 7 d windows from `claude -p /usage`, cached per `bucket` for
        `USAGE_CACHE_SECONDS`. The probe runs with the session settings isolation: no user hook
        and no MCP server loads.

        Raises:
            UsageUnreadable: the probe exited non-zero, timed out, or its answer is not recognised;
                the message quotes the answer. Until the cache time has passed, a read raises the
                same error again without a probe.

        Every claude account without a `quota_bucket` shares one cache entry: all of them run in
        dop's environment, so they read the same Claude Code configuration. The probe blocks its
        caller for one Claude Code start-up (see `ClaudeUsageReader`).
        """
        if self.usage_reader is None:
            probe = self.usage_probe or default_usage_probe(
                self.bin,
                build_settings(
                    bash_timeout_ms=self.bash_timeout_ms, max_bash_timeout_ms=self.max_bash_timeout_ms
                ),
            )
            self.usage_reader = ClaudeUsageReader(probe)
        return self.usage_reader.read(bucket or "")
