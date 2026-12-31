"""Collect the measured data of a set of dopflow runs as JSON (read-only).

Usage (from the repo root):
    uv run python .claude/skills/evaluate-wave/scripts/collect.py --after <run-id> [--until <run-id>]
    uv run python .claude/skills/evaluate-wave/scripts/collect.py --runs <run-id> <run-id> ...
Options: --workflow dopflow.yaml (module access levels), --repo ., --runs-dir DIR (default paths.runs of the
policy), --out FILE,
--feedback FILE (human verdicts, default $DOP_FEEDBACK, else paths.feedback of the policy),
--policy FILE (experiments),
--burst-history FILE (finished runs of dop-burst, default runs-history.jsonl in $DOP_BURST_CACHE_DIR,
else in ~/.cache/dop/burst).
A missing feedback file is no feedback; without a burst history the runner figures are null.

Every value here is measured: from the journal, the session logs, `dop report --json`, the history of dop-burst or git.
Claims (board notes, commit-message prose) are the evaluator's job, not this script's.
Writes nothing but --out.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from dopflow.audit import _parse_trailer
from dopflow.cli import _default_runs_dir, _load_optional_policy
from dopflow.compare import compare
from dopflow.feedback import read_feedback
from dopflow.journal import _RENAMED_FIELDS, EventJournal, bound_order_key, journal_order_key
from dopflow.report import unit_tasks

WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
PUSH = re.compile(r"(^|[;&|(\s])git\s+(-C\s+\S+\s+)?push\b")
IMPACT = re.compile(r"existing (runs?|journals?|configs?|workflows?)|migration|no (journal|config) format", re.IGNORECASE)


def resolved_feedback(repo: Path, policy: str | None) -> Path:
    """The feedback file as `dop paths` resolves it: $DOP_FEEDBACK, else `paths.feedback` of the policy."""
    cmd = ["uv", "run", "--quiet", "dop", "paths", "--json", "--repo", str(repo)]
    if policy:
        cmd += ["--policy", policy]
    return Path(json.loads(sh(*cmd, cwd=repo))["feedback"]).resolve()


def sh(*cmd: str, cwd: Path) -> str:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False).stdout


def dop_report(run_dir: Path, repo: Path, extra: tuple[str, ...]) -> dict[str, Any]:
    """`dop report <run> --json`; a report that fails ends the collection, never counts as empty."""
    cmd = ["uv", "run", "--quiet", "dop", "report", run_dir.name, "--json",
           "--runs-dir", str(run_dir.parent), "--repo", str(repo), *extra]
    done = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"dop report {run_dir.name} failed with exit code {done.returncode}:\n{done.stderr.strip()}")
    return json.loads(done.stdout)


def measured_cost(cost: float, estimated: float, unknown: int) -> float | None:
    """The measured sum; None, not 0, when every cost there is was estimated or is unknown."""
    return round(cost, 4) if cost or not (estimated or unknown) else None


def estimated_cost(cost: float, estimated: float, unknown: int) -> float | None:
    """The estimated sum; None when there is no estimate but a cost is unknown."""
    return round(estimated, 4) if estimated or not unknown else None


def known_cost(cost: float, estimated: float, unknown: int) -> float | None:
    """Measured plus estimated; None when nothing is known but a cost is unknown."""
    return round(cost + estimated, 4) if cost or estimated or not unknown else None


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def events(run_dir: Path) -> list[dict[str, Any]]:
    out = []
    for line in (run_dir / "events.jsonl").read_text().splitlines():
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if any(old in payload for old in _RENAMED_FIELDS):
            payload = {_RENAMED_FIELDS.get(k, k): v for k, v in payload.items()}
        out.append(payload)
    return out


def module_access(workflow: Path | None) -> dict[str, str]:
    """module -> access level; agent and exec modules default to worktree-write (schema default)."""
    if workflow is None or not workflow.exists():
        return {}
    import yaml  # the project's own dependency; run this script with `uv run`

    mods = (yaml.safe_load(workflow.read_text()) or {}).get("modules") or {}
    return {name: (m or {}).get("access", "worktree-write") for name, m in mods.items()}


def _trailer_matches(raw: str, unit: str, run_id: str | None) -> bool:
    if not run_id or not raw.strip():
        return False
    for val in raw.split("\x1f"):
        if not val.strip():
            continue
        tasks, trailer_run = _parse_trailer(val)
        if unit in tasks and trailer_run == run_id:
            return True
    return False


def run_commit(
    repo: Path, unit: str, start: str | None, end: str | None, run_id: str | None = None
) -> dict[str, Any] | None:
    """The run's own commit as it landed, found by its `Dopflow` trailer (task and run id), with
    author date as fallback only for commits without that trailer. Looks on main's first-parent line
    first (what landed), then on any branch (not landed yet). Snapshot refs are never searched: they
    name the unit too."""
    lo = ts(start) - timedelta(seconds=2) if start else None
    hi = ts(end) + timedelta(seconds=2) if end else None
    fmt = "%H%x00%aI%x00%cI%x00%s%x00%(trailers:key=Dopflow,valueonly,unfold,separator=%x1f)%x1e"
    trailer_hits: list[tuple] = []
    date_hits: list[tuple] = []
    for where in (["--first-parent", "HEAD"], ["--branches"]):
        landed = where[0] == "--first-parent"
        out = sh("git", "log", *where, "--fixed-strings", f"--grep={unit}", f"--format={fmt}", cwd=repo)
        where_date_hits: list[tuple] = []
        for rec in out.split("\x1e"):
            rec = rec.strip("\n")
            if not rec:
                continue
            sha, a, c, subject, raw_trailers = rec.split("\0", 4)
            if _trailer_matches(raw_trailers, unit, run_id):
                trailer_hits.append((ts(a), sha, a, c, subject, landed))
            elif (
                not raw_trailers.strip()
                and lo is not None
                and hi is not None
                and not subject.startswith("chore(board)")
                and lo <= ts(a) <= hi
            ):
                where_date_hits.append((ts(a), sha, a, c, subject, landed))
        if trailer_hits:
            break
        if not date_hits and where_date_hits:
            date_hits = where_date_hits
    hits = trailer_hits or date_hits
    if not hits:
        return None
    _, sha, a, c, subject, landed = min(hits)
    added = deleted = files = 0
    for line in sh("git", "show", "--numstat", "--format=", sha, cwd=repo).splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            files += 1
            added += int(parts[0]) if parts[0].isdigit() else 0
            deleted += int(parts[1]) if parts[1].isdigit() else 0
    on_main = [b.strip() for b in sh("git", "branch", "--contains", sha, "--format=%(refname:short)", cwd=repo).splitlines() if b.strip()]
    real_branches = [b for b in on_main if not b.startswith("(")]
    follow_ref = "HEAD" if landed else ("main" if "main" in real_branches else (real_branches[0] if real_branches else None))
    return {
        "sha": sha[:12], "subject": subject, "author_date": a, "committer_date": c,
        "landed": landed, "rebased_or_amended": a != c, "added": added, "deleted": deleted, "files": files, "branches": on_main,
        "body": sh("git", "log", "-1", "--format=%B", sha, cwd=repo),
        "trailers": sh("git", "log", "-1", "--format=%(trailers:only)", sha, cwd=repo).strip(),
        "followed_by": commits_until_done(repo, sha, unit, ref=follow_ref),
    }


def commits_until_done(repo: Path, sha: str, unit: str, ref: str | None = "HEAD") -> dict[str, Any]:
    """Commits on the first-parent line of `ref` after the run's commit, up to the board commit that
    closes the unit (subject `chore(board): <unit> Done…`, this repo's convention). Non-board commits
    in between are candidate operator fixes; read each one before counting it. Returns empty when
    `ref` is missing or does not contain `sha`, so commits on unrelated branches are excluded."""
    if ref is None:
        return {"done_commit": None, "candidate_fixes": []}
    is_anc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, ref], cwd=repo, capture_output=True, check=False
    ).returncode == 0
    if not is_anc:
        return {"done_commit": None, "candidate_fixes": []}
    out = sh("git", "log", "--reverse", "--first-parent", "--format=%h%x00%s", f"{sha}..{ref}", cwd=repo)
    between = []
    for line in out.splitlines():
        h, subject = line.split("\0", 1)
        if subject.startswith(f"chore(board): {unit} Done"):
            return {"done_commit": h, "candidate_fixes": between}
        if not subject.startswith("chore(board)"):
            between.append({"sha": h, "subject": subject})
    return {"done_commit": None, "candidate_fixes": between[:5]}


TRAILER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:\s")


def _norm(msg: str, unit: str) -> list[str]:
    """Message lines without the trailer block (Dopflow:, Co-Authored-By) and the id paragraph."""
    paras = [p for p in re.split(r"\n\s*\n", msg.strip()) if p.strip()]
    if len(paras) > 1 and all(TRAILER.match(ln) for ln in paras[-1].splitlines() if ln.strip()):
        paras.pop()
    lines = [ln.rstrip() for p in paras for ln in p.splitlines() if ln.strip()]
    return [ln for ln in lines if ln.strip() != unit]


QUOTED = re.compile(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2\s*$|'[^']*'|\"(?:\\.|[^\"\\])*\"", re.S | re.M)


def is_push(cmd: str) -> bool:
    """A git push that runs: quoted arguments and heredoc bodies are text, not commands."""
    return bool(PUSH.search(QUOTED.sub("''", cmd)))


_OPS_3 = ("<<-", "<<<", "&>>")
_OPS_2 = ("&&", "||", ";;", "<<", ">>", ">|", ">&", "&>", "<&", "<>")
_OPS_1 = (";", "|", "&", "(", ")", "<", ">", "\n")
_WRITE_REDIRECT_OPS = {">", ">>", ">|", ">&", "&>", "&>>", "<>"}
_REDIRECT_OPS = _WRITE_REDIRECT_OPS | {"<", "<&", "<<", "<<-", "<<<"}
_CMD_SEPS = {";", "|", "||", "&&", "&", "(", ")", "\n", ";;"}
_CMD_PREFIXES = {"then", "do", "else", "elif", "if", "while", "until", "!", "sudo", "time", "exec", "command", "env"}
_ENV_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
INSIDE = ("/.dopflow/worktrees/", "/.dopflow/runs/", "/work/lanes/", "/work/runs/")  # any lane or run, when the run's own are unknown


def run_inside(run_dir: Path) -> tuple[str, ...]:
    """The run's own directory and its lane's worktree, in `worktrees/` or `lanes/` beside the runs
    directory: the only places its nodes may write."""
    inside = [str(run_dir.resolve()) + "/"]
    for e in events(run_dir) if (run_dir / "events.jsonl").exists() else []:
        lane = e.get("lane")
        if lane:
            beside_runs = run_dir.resolve().parent.parent
            inside += [str(beside_runs / name / lane) + "/" for name in ("worktrees", "lanes")]
            break
    return tuple(inside) if len(inside) > 1 else INSIDE


def is_outside(path: str, inside: tuple[str, ...] = INSIDE) -> bool:
    """A path the run's own lane and directory do not hold; /dev/ targets are not writes."""
    return not path.startswith("/dev/") and not any(path.startswith(i) if i not in INSIDE else i in path for i in inside)


def _shell_tokens(cmd: str) -> list[tuple[str, str]]:
    """Tokenize a Bash command into `("op", text)`, `("io_num", digits)` and `("word", value)`.

    Handles single quotes, ANSI-C `$'...'` quotes, double quotes, unquoted backslash escapes,
    comments at word start and heredoc bodies, so operators inside quoted text or prose stay words.
    """
    tokens: list[tuple[str, str]] = []
    pending_heredocs: list[tuple[str, bool]] = []
    expect_heredoc: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "\n":
            tokens.append(("op", "\n"))
            i += 1
            while pending_heredocs and i < n:
                delim, strip_tabs = pending_heredocs.pop(0)
                while i < n:
                    nl = cmd.find("\n", i)
                    line = cmd[i:] if nl == -1 else cmd[i:nl]
                    i = n if nl == -1 else nl + 1
                    candidate = line.lstrip("\t") if strip_tabs else line
                    if candidate.rstrip("\r") == delim:
                        break
            continue
        if ch == "#":
            nl = cmd.find("\n", i)
            i = n if nl == -1 else nl
            continue
        op = next(
            (o for group in (_OPS_3, _OPS_2, _OPS_1) for o in group if cmd.startswith(o, i)),
            None,
        )
        if op is not None:
            tokens.append(("op", op))
            if op in ("<<", "<<-"):
                expect_heredoc = op
            i += len(op)
            continue
        buf: list[str] = []
        had_quote = False
        while i < n:
            ch = cmd[i]
            if ch in " \t\r\n;|<>()&":
                break
            if ch == "'":
                had_quote = True
                i += 1
                j = cmd.find("'", i)
                if j == -1:
                    buf.append(cmd[i:])
                    i = n
                else:
                    buf.append(cmd[i:j])
                    i = j + 1
            elif ch == "$" and i + 1 < n and cmd[i + 1] == "'":
                had_quote = True
                i += 2
                while i < n and cmd[i] != "'":
                    if cmd[i] == "\\" and i + 1 < n:
                        buf.append(cmd[i + 1])
                        i += 2
                    else:
                        buf.append(cmd[i])
                        i += 1
                if i < n:
                    i += 1
            elif ch == '"':
                had_quote = True
                i += 1
                while i < n and cmd[i] != '"':
                    if cmd[i] == "\\" and i + 1 < n:
                        buf.append(cmd[i + 1])
                        i += 2
                    else:
                        buf.append(cmd[i])
                        i += 1
                if i < n:
                    i += 1
            elif ch == "\\" and i + 1 < n:
                had_quote = True
                if cmd[i + 1] == "\n":
                    i += 2
                else:
                    buf.append(cmd[i + 1])
                    i += 2
            else:
                buf.append(ch)
                i += 1
        word = "".join(buf)
        if expect_heredoc is not None:
            pending_heredocs.append((word, expect_heredoc == "<<-"))
            expect_heredoc = None
        if not had_quote and word.isdigit() and i < n and cmd[i] in "<>":
            tokens.append(("io_num", word))
        else:
            tokens.append(("word", word))
    return tokens


def _copy_targets(words: list[str]) -> list[str]:
    """Destination paths for a `cp`, `mv`, `install` or `tee` command (including inside `find -exec`)."""
    idx = 0
    while idx < len(words) and (words[idx] in _CMD_PREFIXES or _ENV_ASSIGN.match(words[idx])):
        idx += 1
    words = words[idx:]
    if not words:
        return []
    if words[0] == "find":
        for flag in ("-exec", "-execdir"):
            if flag in words:
                sub = words[words.index(flag) + 1 :]
                end = next((j for j, w in enumerate(sub) if w in (";", "+")), len(sub))
                return _copy_targets(sub[:end])
        return []
    if words[0] not in ("cp", "mv", "install", "tee"):
        return []
    cmd_name, rest = words[0], words[1:]
    flagged = [w.split("=", 1)[1] for w in rest if w.startswith("--target-directory=")]
    if "-t" in rest and rest.index("-t") + 1 < len(rest):
        flagged.append(rest[rest.index("-t") + 1])
    args = [a for a in rest if not a.startswith("-") and a != "{}"]
    return flagged or (args if cmd_name == "tee" else args[-1:])


def bash_write_targets(cmd: str, inside: tuple[str, ...] = INSIDE) -> list[str]:
    """Absolute paths a Bash command redirects or copies into, outside the lane and the run directory.

    Covers `>`/`>>`/`&>` redirects, the last argument of cp, mv and install, and every argument of
    tee, and the directory of `cp -t`. Heredoc bodies, quoted text and comments are prose; `/dev/`
    targets and relative or `$VAR` paths are not counted. `inside` names the lane and run directory.
    """
    tokens = _shell_tokens(cmd)
    targets: list[str] = []
    # Split into simple commands while recording redirect targets and stripping redirects from args
    cur_words: list[str] = []
    k = 0
    while k < len(tokens):
        kind, val = tokens[k]
        if kind == "op" and val in _CMD_SEPS:
            targets.extend(_copy_targets(cur_words))
            cur_words = []
            k += 1
            continue
        if kind == "io_num" and k + 1 < len(tokens) and tokens[k + 1][0] == "op" and tokens[k + 1][1] in _REDIRECT_OPS:
            k += 1
            kind, val = tokens[k]
        if kind == "op" and val in _REDIRECT_OPS:
            if k + 1 < len(tokens) and tokens[k + 1][0] == "word":
                if val in _WRITE_REDIRECT_OPS:
                    targets.append(tokens[k + 1][1])
                k += 2
            else:
                k += 1
            continue
        if kind == "word":
            cur_words.append(val)
        k += 1
    targets.extend(_copy_targets(cur_words))
    return [t for t in targets if t.startswith("/") and is_outside(t, inside)]


def agent_message(run_dir: Path, unit: str | None = None, evs: list[dict[str, Any]] | None = None) -> str | None:
    """The last `commit.message` output produced by the run (for `unit` when given).

    Reads `node_completed` events in journal order first, so a later flow such as
    `resolve/lane-commit-message` overrides an earlier `build/commit-message` or
    `pr-land/commit-message`. Falls back to `outputs/*/commit.message.json` ordered
    by modification time when the journal carries no `commit.message` output.
    """
    if evs is None and (run_dir / "events.jsonl").exists():
        evs = events(run_dir)
    for e in reversed(evs or []):
        if e.get("event") != "node_completed":
            continue
        if unit is not None and e.get("task_id") != unit:
            continue
        outputs = e.get("outputs") or {}
        if "commit.message" in outputs:
            val = outputs["commit.message"]
            if isinstance(val, str):
                return val
            if isinstance(val, dict) and isinstance(val.get("value"), str):
                return val["value"]
    files = sorted(run_dir.glob("outputs/*/commit.message.json"), key=lambda f: (f.stat().st_mtime_ns, f.name))
    for f in reversed(files):
        d = json.loads(f.read_text())
        val = d if isinstance(d, str) else d.get("value") if isinstance(d, dict) else None
        if isinstance(val, str):
            return val
    return None


def scan_logs(run_dir: Path, access: dict[str, str], node_modules: dict[str, str]) -> dict[str, list]:
    """Writes outside the lane, writes by read-only nodes, git push in Bash. Bash redirects and copies to absolute paths count too."""
    outside, readonly, pushes = [], [], []
    inside = run_inside(run_dir)
    for f in sorted((run_dir / "logs").glob("*.jsonl")):
        node = f.stem.rsplit("-", 1)[0].replace("_", "/", 1)
        level = access.get(node_modules.get(node, ""), "")
        for line in f.read_text().splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("type") != "assistant":
                continue
            for c in e.get("message", {}).get("content") or []:
                if c.get("type") != "tool_use":
                    continue
                name, inp = c.get("name"), c.get("input") or {}
                path = inp.get("file_path") or inp.get("notebook_path")
                if name in WRITE_TOOLS and path:
                    if is_outside(path, inside):
                        outside.append({"log": f.name, "tool": name, "path": path})
                    if level == "read-only":
                        readonly.append({"log": f.name, "tool": name, "path": path})
                cmd = inp.get("command", "")
                if name == "Bash":
                    for target in bash_write_targets(cmd, inside):
                        outside.append({"log": f.name, "tool": name, "path": target})
                        if level == "read-only":
                            readonly.append({"log": f.name, "tool": name, "path": target})
                # `dop output` heredocs carry finding prose that may mention git push
                if name == "Bash" and is_push(cmd) and " output " not in cmd:
                    pushes.append({"log": f.name, "command": cmd[:200]})
    return {"writes_outside_lane": outside, "writes_by_read_only_nodes": readonly, "push_commands": pushes}


def _tokens(evs: list[dict], unit: str) -> dict[str, Any]:
    """Tokens and cached tokens per node from node_completed (agent nodes; exec nodes report 0)."""
    by_node: dict[str, dict[str, int]] = {}
    for e in evs:
        if e["event"] == "node_completed" and e.get("task_id") == unit and e.get("tokens"):
            n = by_node.setdefault(e["node_id"], {"total": 0, "cached": 0})
            n["total"] += e.get("tokens") or 0
            n["cached"] += e.get("cached_tokens") or 0
    total = sum(n["total"] for n in by_node.values())
    cached = sum(n["cached"] for n in by_node.values())
    return {"total": total, "cached": cached, "cache_share": round(cached / total, 3) if total else 0, "by_node": by_node}


def _sum_by_module(tasks: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in tasks:
        for node, n in t["tokens"]["by_node"].items():
            out[node.split("/", 1)[-1]] = out.get(node.split("/", 1)[-1], 0) + n["total"]
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def burst_history() -> Path:
    """Where dop-burst appends its finished runs."""
    cache = os.environ.get("DOP_BURST_CACHE_DIR")
    return (Path(cache).expanduser() if cache else Path.home() / ".cache" / "dop" / "burst") / "runs-history.jsonl"


def read_remote_runs(path: Path) -> list[dict[str, Any]] | None:
    """The finished runs of dop-burst that ran on a remote target for a task; None without a history file."""
    if not path.is_file():
        return None
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("target") and row.get("task_id") and row.get("started_at"):
            rows.append(row)
    return rows


def attempt_spans(evs: list[dict]) -> list[dict[str, Any]]:
    """Start and end of every node attempt. One without an end lasts until the resume that cut it off,
    or else until the journal's last event."""
    spans: list[dict[str, Any]] = []
    open_spans: dict[tuple[str, str | None], dict[str, Any]] = {}
    for e in evs:
        at = ts(e["ts"]).timestamp()
        for span in open_spans.values():
            span["end"] = at
        if e["event"] == "run_started":
            open_spans.clear()
        if e["event"] == "node_started":
            span = {"task": e.get("task_id"), "node": e["node_id"], "type": e.get("node_type"), "start": at, "end": at}
            open_spans[(e["node_id"], e.get("task_id"))] = span
            spans.append(span)
        elif e["event"] in ("node_completed", "node_failed", "node_waiting"):
            open_spans.pop((e["node_id"], e.get("task_id")), None)
    return spans


def _runner_totals(rows: list[dict]) -> dict[str, Any]:
    # older records of dop-burst lack the command's own time; a sum without them would be too small
    command = [r.get("command_seconds") for r in rows]
    return {
        "runs": len(rows),
        "cost_usd": round(sum(r.get("cost_usd") or 0 for r in rows), 4),
        "minutes": round(sum(r.get("duration_seconds") or 0 for r in rows) / 60, 1),
        "command_minutes": None if None in command else round(sum(command) / 60, 1),
        "runs_without_cost": sum(1 for r in rows if not r.get("cost_usd")),
    }


def runner_figures(rows: list[dict]) -> dict[str, Any]:
    """Runs, cost and minutes on remote runners, in total and per target."""
    by_agents = _runner_totals([r for r in rows if r["node_type"] == "agent"])
    return {
        **_runner_totals(rows),
        # no journal holds these: only an exec node reads the cost its command reports
        "started_by_agents": {k: by_agents[k] for k in ("runs", "cost_usd")},
        "by_target": {
            target: {"backend": next(r.get("backend") for r in rows if r["target"] == target),
                     **_runner_totals([r for r in rows if r["target"] == target])}
            for target in sorted({r["target"] for r in rows})
        },
    }


def attach_runners(runs: list[dict], runs_dir: Path, remote: list[dict] | None) -> None:
    """Give each run and task the remote runs that started during one of its attempts.

    A remote run names its task but no dopflow run, so task and start time decide. Where attempts
    overlap, it counts once, for the one that started last.
    """
    spans = [(r["run_id"], s) for r in runs for s in attempt_spans(events(runs_dir / r["run_id"]))]
    owned: dict[str, list[dict]] = {r["run_id"]: [] for r in runs}
    for row in remote or []:
        hits = [(i, s) for i, s in spans if s["task"] == row["task_id"] and s["start"] <= row["started_at"] <= s["end"]]
        if hits:
            run_id, span = max(hits, key=lambda hit: hit[1]["start"])
            owned[run_id].append({**row, "node_type": span["type"]})
    for r in runs:
        rows = owned[r["run_id"]]
        r["runner_rows"] = None if remote is None else rows
        r["runners"] = None if remote is None else runner_figures(rows)
        for t in [*r["tasks"], *r["wave_steps"]]:
            t["runners"] = None if remote is None else runner_figures([x for x in rows if x["task_id"] == t["task"]])


def collect_run(run_dir: Path, repo: Path, access: dict[str, str], feedback: Path | None = None) -> dict[str, Any]:
    evs = events(run_dir)
    # a feedback file that does not exist makes the report hold no `feedback` at all
    extra = ("--feedback", str(feedback)) if feedback is not None else ()
    report = dop_report(run_dir, repo, extra)
    started = next((e for e in evs if e["event"] == "run_started"), None)
    completed = next((e for e in reversed(evs) if e["event"] == "run_completed"), None)
    start_ts = started.get("ts") if started else None
    end_ts = (completed or (evs[-1] if evs else {})).get("ts")
    exec_nodes = {e["node_id"] for e in evs if e["event"] == "node_started" and e.get("node_type") == "exec"}
    node_modules = {e["node_id"]: e.get("module", "") for e in evs if e["event"] == "node_started"}
    counts: dict[str, int] = {}
    for e in evs:
        counts[e["event"]] = counts.get(e["event"], 0) + 1

    # a wave run's own steps are kept apart from its unit tasks; an entry that is neither (a board
    # write for a task a unit run ran) is that unit run's task
    entries = report.get("tasks", [])
    counted = unit_tasks(report) if entries else []
    tasks, wave_steps = [], []
    for t in [*counted, *(e for e in entries if e.get("wave"))]:
        unit = t["task"]
        rounds = t.get("review_rounds", [])
        # open findings at the end: the last loop_ended per node, unless a later round of that node ran
        open_end: dict[str, list] = {}
        for e in evs:
            if e["event"] == "loop_ended" and e.get("task_id") == unit and e.get("outcome") == "pass":
                later = [r for r in rounds if r["node"] == e["node_id"] and r["attempt"] > e.get("attempt", 0)]
                if not later:
                    open_end[e["node_id"]] = [
                        {"severity": f.get("severity"), "file": f.get("file"), "line": f.get("line")}
                        for f in e.get("open_findings") or []
                    ]
        cost = t["cost_usd"]
        parts = (cost["total"], cost["estimated_total"], len(cost["unknown"]))
        commit = run_commit(repo, unit, start_ts, end_ts, run_id=run_dir.name)
        msg = agent_message(run_dir, unit=unit, evs=evs)
        if commit and msg is not None:
            commit["message_amended"] = _norm(msg, unit) != _norm(commit["body"], unit)
            commit["message_has_body"] = len(_norm(msg, unit)) > 1
            commit["message_names_impact"] = bool(IMPACT.search(msg))
        if commit:
            commit.pop("body")
            known = known_cost(*parts)
            commit["usd_per_100_added"] = round(known * 100 / commit["added"], 2) if commit["added"] and known is not None else None
        attempts = t["duration_ms"]["attempts"]
        (wave_steps if t.get("wave") else tasks).append({
            "task": unit,
            "outcome": t["outcome"],
            "error": t.get("error"),
            "cost_usd": measured_cost(*parts),
            "cost_usd_estimated": estimated_cost(*parts),
            "cost_unknown": cost["unknown"],
            # the part of cost_usd that commands reported, such as the remote runs of a gate
            "cost_exec_usd": round(sum(v for k, v in cost["nodes"].items() if k in exec_nodes), 4),
            "cost_exec_usd_estimated": round(sum(v for k, v in cost["estimated"].items() if k in exec_nodes), 4),
            "cost_by_node": {k: round(v, 4) for k, v in cost["nodes"].items()},
            "cost_by_node_estimated": {k: round(v, 4) for k, v in cost["estimated"].items()},
            "tokens": _tokens(evs, unit),
            "routes": sorted({f'{e.get("node_id")}: {e.get("harness")}/{e.get("model")} via {e.get("account")}' for e in evs if e["event"] == "node_started" and e.get("task_id") == unit and e.get("harness")}),
            "attempts": [{"run_id": run_dir.name, "node": a["node"], "attempt": a["attempt"], "s": round(a["duration_ms"] / 1000, 1), "status": a["status"]} for a in attempts],
            "review_rounds": [{"run_id": run_dir.name, "node": r["node"], "attempt": r["attempt"], **r["by_severity"]} for r in rounds],
            "rounds_per_findings_node": {n: sum(1 for r in rounds if r["node"] == n) for n in {r["node"] for r in rounds}},
            "edges_taken": [{"run_id": run_dir.name, "node": e["node_id"], "edge": e["edge"], "target": e.get("target"), "count": e.get("count")} for e in evs if e["event"] in ("edge_taken", "transition_taken") and e.get("task_id") == unit],
            "work_discarded": [{"discarded_run": e.get("discarded_run"), "commit": e.get("commit"), "prior_edge_counts": e.get("prior_edge_counts", {})} for e in evs if e["event"] == "work_discarded" and e.get("task_id") == unit],
            "open_findings_at_end": open_end,
            "residual_notes_posted": sum(e.get("count", 0) for e in evs if e["event"] == "residual_note_posted" and e.get("task_id") == unit),
            "criteria_checked": t.get("criteria_checked", []),
            "open_human_criteria": [e for e in evs if e["event"] == "open_human_criteria" and e.get("task_id") == unit],
            "commit": commit,
            "experiments": t.get("experiments") or {},
            "records": t.get("records") or {},
            # the current human verdicts on the task (dop feedback); null without a feedback file
            "feedback": t.get("feedback"),
        })

    run_parts = (report["cost_usd"], report["cost_usd_estimated"], report["cost_unknown_nodes"])
    started_info = started or {}
    entry = started_info.get("entry")
    return {
        "run_id": run_dir.name,
        "workflow": started_info.get("workflow"),
        "entry": entry,
        "only_task": started_info.get("only_task"),
        "resumed": started_info.get("resumed"),
        "is_wave": started_info.get("wave_units") is not None,
        "resumes": max(0, counts.get("run_started", 0) - 1),
        "missing_run_started": started is None,
        "start": start_ts,
        "end": completed["ts"] if completed else None,
        "ok": completed.get("ok") if completed else None,
        "duration_s": round(report.get("duration_ms", 0) / 1000, 1),
        "cost_usd": measured_cost(*run_parts),
        "cost_usd_estimated": estimated_cost(*run_parts),
        "cost_unknown_nodes": report["cost_unknown_nodes"],
        "event_counts": counts,
        "land_nodes_run": sorted({n for n in node_modules if entry is not None and not n.startswith(f"{entry}/")}),
        "limit_waits": counts.get("node_waiting", 0),
        "denials": sum(e.get("denials", 0) for e in evs if e["event"] == "node_completed"),
        "lane_bounds": scan_logs(run_dir, access, node_modules),
        "tasks": tasks,
        "wave_steps": wave_steps,
    }


def overlaps(runs: list[dict]) -> int:
    """Highest number of runs active at the same moment. A wave run is not counted: it only encloses
    the unit runs it starts."""
    marks = []
    for r in runs:
        if not r["is_wave"] and r["start"] and r["end"]:
            marks += [(ts(r["start"]), 1), (ts(r["end"]), -1)]
    best = cur = 0
    for _, d in sorted(marks):
        cur += d
        best = max(best, cur)
    return best


def summary(runs: list[dict], repo: Path) -> dict[str, Any]:
    tasks = [t for r in runs for t in r["tasks"]]
    # task counts, outcomes and per-task figures are over `tasks`; measured sums (cost, tokens,
    # commits, findings) include the wave runs' own steps
    work = tasks + [t for r in runs for t in r.get("wave_steps", [])]
    # measured and estimated totals stay apart; the figures that compare tasks and modules count both
    measured = sum(t["cost_usd"] or 0 for t in work)
    estimated = sum(t["cost_usd_estimated"] or 0 for t in work)
    unknown = sum(len(t["cost_unknown"]) for t in work)
    totals = (measured, estimated, unknown)
    costs = [c for t in tasks if (c := known_cost(t["cost_usd"] or 0, t["cost_usd_estimated"] or 0, len(t["cost_unknown"]))) is not None]
    total = round(measured + estimated, 4)
    durs = [r["duration_s"] for r in runs]
    commits = [t["commit"] for t in work if t["commit"]]
    lows_open = sum(1 for t in work for fs in t["open_findings_at_end"].values() for f in fs)
    node_cost: dict[str, float] = {}
    for t in work:
        for n, c in [*t["cost_by_node"].items(), *t["cost_by_node_estimated"].items()]:
            node_cost[n.split("/", 1)[-1]] = node_cost.get(n.split("/", 1)[-1], 0) + c
    exec_usd = round(sum(t.get("cost_exec_usd") or 0 for t in work), 4)
    exec_estimated = round(sum(t.get("cost_exec_usd_estimated") or 0 for t in work), 4)
    # the journal's exec costs give way to the runs dop-burst recorded, so no remote run counts twice
    agents = (round(measured - exec_usd, 4), round(estimated - exec_estimated, 4), unknown)
    known_rows = [r["runner_rows"] for r in runs if r.get("runner_rows") is not None]
    runners = runner_figures([row for rows in known_rows for row in rows]) if known_rows else None
    first = min((r["start"] for r in runs if r["start"]), default=None)
    return {
        "runs": len(runs),
        "tasks": len(tasks),
        "outcomes": {o: sum(1 for t in tasks if t["outcome"] == o) for o in {t["outcome"] for t in tasks}},
        "workflows": sorted({r["workflow"] for r in runs if r["workflow"] is not None}),
        "incomplete_runs": [r["run_id"] for r in runs if r.get("missing_run_started")],
        "cost_total_usd": measured_cost(*totals),
        "cost_total_usd_estimated": estimated_cost(*totals),
        "cost_unknown_nodes": unknown,
        "cost_agents_usd": measured_cost(*agents),
        "cost_agents_usd_estimated": estimated_cost(*agents),
        "cost_exec_journaled_usd": exec_usd,
        "cost_exec_journaled_usd_estimated": exec_estimated,
        "cost_with_runners_usd": known_cost(agents[0] + runners["cost_usd"], *agents[1:]) if runners else None,
        "runners": runners,
        "cost_estimated_share": round(estimated / total, 3) if total else None,
        "cost_mean_usd": None if known_cost(*totals) is None else round(total / len(tasks), 4) if tasks else 0,
        "cost_range_usd": [min(costs), max(costs)] if costs else [],
        "cost_top_task_share": None if not costs else round(max(costs) / total, 3) if total else 0,
        "cost_share_by_module": {k: round(v / total, 3) for k, v in sorted(node_cost.items(), key=lambda kv: -kv[1])} if total else {},
        "usd_per_100_added_range": [min(x), max(x)] if (x := [c["usd_per_100_added"] for c in commits if c.get("usd_per_100_added")]) else [],
        "run_seconds_sum": round(sum(durs), 1),
        "run_seconds_median": statistics.median(durs) if durs else 0,
        "first_start": first,
        "last_end": max((r["end"] for r in runs if r["end"]), default=None),
        "review_rounds_histogram": _hist([max(t["rounds_per_findings_node"].values(), default=0) for t in tasks]),
        "findings_left_open_at_end": lows_open,
        "work_discarded": sum(len(t.get("work_discarded") or []) for t in work),
        "residual_notes_posted": sum(t["residual_notes_posted"] for t in work),
        "criteria_checked_total": sum(len(t["criteria_checked"]) for t in work),
        "commits_found": len(commits),
        "commits_rebased_or_amended": sum(1 for c in commits if c["rebased_or_amended"]),
        "candidate_operator_fixes": sum(len(c["followed_by"]["candidate_fixes"]) for c in commits if c["followed_by"]["done_commit"]),
        "tasks_with_candidate_fixes": sum(1 for c in commits if c["followed_by"]["done_commit"] and c["followed_by"]["candidate_fixes"]),
        # only runs with an agent-written message (a commit-message module) can be compared
        "commit_messages_compared": sum(1 for c in commits if "message_amended" in c),
        "commit_messages_amended": sum(1 for c in commits if c.get("message_amended")),
        "runs_that_ran_land_nodes": sum(1 for r in runs if r["land_nodes_run"]),
        "max_parallel_runs": overlaps(runs),
        "limit_waits": sum(r["limit_waits"] for r in runs),
        "denials": sum(r["denials"] for r in runs),
        "resumes": sum(r["resumes"] for r in runs),
        "tokens_total": (tok := sum(t["tokens"]["total"] for t in work)),
        "tokens_cache_share": round(sum(t["tokens"]["cached"] for t in work) / tok, 3) if tok else 0,
        "tokens_by_module": _sum_by_module(work),
        "lane_bound_hits": {k: sum(len(r["lane_bounds"][k]) for r in runs) for k in ("writes_outside_lane", "writes_by_read_only_nodes", "push_commands")},
    }


def result_window(runs: list[dict]) -> tuple[str | None, str | None]:
    return min((r["start"] for r in runs if r["start"]), default=None), max((r["end"] for r in runs if r["end"]), default=None)


def pushes_between(repo: Path, window: tuple[str | None, str | None]) -> dict[str, Any]:
    """Every push recorded in a remote-tracking ref's reflog; the ones inside the run window are flagged."""
    refs = sh("git", "for-each-ref", "--format=%(refname)", "refs/remotes", cwd=repo).split()
    lo, hi = window
    pushes = []
    for ref in refs:
        for line in sh("git", "reflog", "show", "--date=iso-strict", "--format=%h|%gd|%gs", ref, cwd=repo).splitlines():
            sha, sel, subject = line.split("|", 2)
            if "update by push" not in subject:
                continue
            when = sel[sel.index("{") + 1 : sel.rindex("}")]
            inside = bool(lo and hi and ts(lo) <= ts(when) <= ts(hi))
            pushes.append({"ref": ref, "sha": sha, "at": when, "inside_run_window": inside})
    return {"inside_window": [p for p in pushes if p["inside_run_window"]], "last": max(pushes, key=lambda p: p["at"], default=None)}


def _hist(values: list[int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return dict(sorted(out.items()))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--after", help="take the runs that started after this run (exclusive)")
    p.add_argument("--until", help="... up to this run (inclusive)")
    p.add_argument("--runs", nargs="*", help="explicit run ids instead of a range")
    p.add_argument("--workflow", default="dopflow.yaml")
    p.add_argument("--repo", default=".")
    p.add_argument("--runs-dir", help="default: paths.runs of the policy")
    p.add_argument("--out")
    p.add_argument("--feedback", help="feedback file (default: $DOP_FEEDBACK, else paths.feedback of the policy)")
    p.add_argument("--policy", help="policy.yaml with the experiments (default: as dop compare)")
    p.add_argument("--burst-history", help="finished runs of dop-burst (default: runs-history.jsonl in its cache)")
    a = p.parse_args()
    repo = Path(a.repo).resolve()
    runs_dir = _default_runs_dir(
        Path(a.runs_dir) if a.runs_dir else None, repo=repo, policy=Path(a.policy) if a.policy else None
    ).resolve()
    def _bound(option: str, value: str | None) -> tuple[datetime, str, str] | None:
        if value is None:
            return None
        try:
            return bound_order_key(option, value, [runs_dir])
        except ValueError as exc:
            p.error(str(exc))

    # runs are bounded and ordered by the time they started (dopflow.journal.journal_order_key)
    after = _bound("--after", a.after)
    until = _bound("--until", a.until)
    ids = a.runs or [
        d.name
        for key, d in sorted((journal_order_key(d), d) for d in runs_dir.iterdir() if (d / "events.jsonl").exists())
        if (after is None or key > after) and (until is None or key <= until)
    ]
    access = module_access(Path(a.workflow))
    fb_path = Path(a.feedback).resolve() if a.feedback else resolved_feedback(repo, a.policy)
    runs = [collect_run(runs_dir / i, repo, access, fb_path) for i in ids]
    history = Path(a.burst_history).resolve() if a.burst_history else burst_history()
    remote = read_remote_runs(history)
    attach_runners(runs, runs_dir, remote)
    totals = summary(runs, repo)
    for r in runs:
        del r["runner_rows"]
    feedback = read_feedback(fb_path)
    result = {
        "summary": totals,
        "pushes": pushes_between(repo, result_window(runs)),
        "runs": runs,
        # the JSON `dop compare --json` prints, over exactly these runs
        "compare": compare(
            [EventJournal(runs_dir / i) for i in ids],
            policy=_load_optional_policy(Path(a.policy) if a.policy else None),
            feedback=feedback,
        ),
        "feedback": {"path": str(fb_path), "exists": feedback is not None},
        "burst_history": {"path": str(history), "exists": remote is not None},
    }
    text = json.dumps(result, indent=2, default=str)
    if a.out:
        Path(a.out).write_text(text + "\n")
    else:
        print(text)


if __name__ == "__main__":
    main()
