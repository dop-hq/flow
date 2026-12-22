"""Shared file-backed memory (Option A: single-machine local state).

Slack Socket Mode and local terminal harnesses (`claude`, `agy`) read and update the same
local `~/.dopflow-pm/<project>/PM_STATE.md` and append-only `log/YYYY-MM.md` outside Git
feature branches, alongside repo-tracked `docs/product/ROADMAP.md` and `docs/product/DECISIONS.md`.
"""

from __future__ import annotations

import fcntl
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_STATE_TEMPLATE = """# PM State

## Active Waves & Runs

- none

## Open Questions

- none

## Current Priorities

- none

## Agreed Next Steps

- none
"""

DEFAULT_DECISIONS_HEADER = """# Product Decisions

Append-only product decision log (written only after explicit operator `Go`).

| Date | Decision | Reason |
|---|---|---|
"""

_MILESTONE_RE = re.compile(r"^##\s+Active Milestone\s*$\n+(.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL)
_NON_GOALS_RE = re.compile(r"^##\s+Non-Goals?\s*$\n+(.*?)(?=^##\s|\Z)", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class RoadmapSummary:
    """Parsed active milestone and explicit Non-Goals from `docs/product/ROADMAP.md`."""

    active_milestone: str
    non_goals: list[str]
    raw: str


class PmMemoryStore:
    """Concurrent-safe local working memory and repo-tracked product truth reader."""

    def __init__(self, *, state_dir: Path, repo: Path) -> None:
        self.state_dir = state_dir.expanduser().resolve()
        self.repo = repo.resolve()

    @property
    def state_path(self) -> Path:
        """Path to local working memory `PM_STATE.md`."""
        return self.state_dir / "PM_STATE.md"

    @property
    def log_dir(self) -> Path:
        """Directory holding append-only episodic logs (`YYYY-MM.md`)."""
        return self.state_dir / "log"

    @property
    def lock_path(self) -> Path:
        """File lock coordinating concurrent Slack and terminal updates."""
        return self.state_dir / ".memory.lock"

    @property
    def roadmap_path(self) -> Path:
        """Repo-tracked product roadmap (`docs/product/ROADMAP.md`)."""
        return self.repo / "docs" / "product" / "ROADMAP.md"

    @property
    def decisions_path(self) -> Path:
        """Repo-tracked append-only product decision log (`docs/product/DECISIONS.md`)."""
        return self.repo / "docs" / "product" / "DECISIONS.md"

    def log_path(self, now: datetime | None = None) -> Path:
        """Path to the current month's episodic log (`log/YYYY-MM.md`)."""
        ts = now or datetime.now(UTC)
        return self.log_dir / f"{ts:%Y-%m}.md"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def ensure_initialized(self) -> Path:
        """Ensure local `PM_STATE.md` and `log/` exist without touching Git branches."""
        with self._locked():
            self.log_dir.mkdir(parents=True, exist_ok=True)
            if not self.state_path.exists():
                self._atomic_write(self.state_path, DEFAULT_STATE_TEMPLATE)
        return self.state_path

    def read_state(self) -> str:
        """Read `PM_STATE.md`, returning the default template if not yet initialized."""
        if not self.state_path.is_file():
            return DEFAULT_STATE_TEMPLATE
        with self._locked():
            return self.state_path.read_text(encoding="utf-8")

    def write_state(self, content: str) -> None:
        """Atomically replace `PM_STATE.md` under lock."""
        text = content.rstrip() + "\n"
        with self._locked():
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._atomic_write(self.state_path, text)

    def state_line_count(self) -> int:
        """Line count of `PM_STATE.md` for the deterministic distillation guard."""
        return len(self.read_state().splitlines())

    def needs_distillation(self, max_lines: int = 120) -> bool:
        """Return `True` when `PM_STATE.md` exceeds `max_lines`."""
        return self.state_line_count() > max_lines

    def append_log(
        self,
        *,
        channel: str,
        topic: str,
        outcome: str,
        now: datetime | None = None,
    ) -> Path:
        """Append one distilled entry (`YYYY-MM-DD | channel | topic | outcome`) to `log/YYYY-MM.md`."""
        ts = now or datetime.now(UTC)
        target = self.log_path(ts)
        clean_channel = channel.replace("|", "/").strip()
        clean_topic = topic.replace("|", "/").replace("\n", " ").strip()
        clean_outcome = outcome.replace("|", "/").replace("\n", " ").strip()
        line = f"- {ts:%Y-%m-%d} | {clean_channel} | {clean_topic} | {clean_outcome}\n"
        with self._locked():
            self.log_dir.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                header = f"# PM Episodic Log — {ts:%Y-%m}\n\n"
                target.write_text(header + line, encoding="utf-8")
            else:
                with target.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        return target

    def search_logs(self, query: str) -> list[str]:
        """Search all `log/YYYY-MM.md` entries case-insensitively by keyword or task ID."""
        if not self.log_dir.is_dir():
            return []
        needle = query.lower()
        matches: list[str] = []
        for path in sorted(self.log_dir.glob("*.md")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if needle in line.lower():
                    matches.append(f"{path.name}: {line}")
        return matches

    def read_roadmap(self) -> RoadmapSummary:
        """Read and parse `docs/product/ROADMAP.md`."""
        if not self.roadmap_path.is_file():
            return RoadmapSummary(active_milestone="", non_goals=[], raw="")
        raw = self.roadmap_path.read_text(encoding="utf-8")
        milestone = ""
        if m := _MILESTONE_RE.search(raw):
            for line in m.group(1).splitlines():
                stripped = line.strip().lstrip("-* ").strip()
                if stripped:
                    milestone = stripped.strip("`*")
                    break
        non_goals: list[str] = []
        if ng := _NON_GOALS_RE.search(raw):
            for line in ng.group(1).splitlines():
                stripped = line.strip()
                if stripped.startswith(("-", "*")):
                    item = stripped.lstrip("-* ").strip()
                    if item:
                        non_goals.append(item)
        return RoadmapSummary(active_milestone=milestone, non_goals=non_goals, raw=raw)

    def read_decisions(self) -> str:
        """Read `docs/product/DECISIONS.md`, returning empty string if absent."""
        if not self.decisions_path.is_file():
            return ""
        return self.decisions_path.read_text(encoding="utf-8")

    def append_decision(
        self,
        *,
        decision: str,
        reason: str,
        operator_go: bool,
        now: datetime | None = None,
    ) -> Path:
        """Append a product decision to `docs/product/DECISIONS.md` only after explicit operator `Go`."""
        if not operator_go:
            raise PermissionError("Writing to docs/product/DECISIONS.md requires explicit operator Go")
        ts = now or datetime.now(UTC)
        clean_decision = decision.replace("|", "/").replace("\n", " ").strip()
        clean_reason = reason.replace("|", "/").replace("\n", " ").strip()
        row = f"| {ts:%Y-%m-%d} | {clean_decision} | {clean_reason} |\n"
        self.decisions_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.decisions_path.exists():
            self.decisions_path.write_text(DEFAULT_DECISIONS_HEADER + row, encoding="utf-8")
        else:
            with self.decisions_path.open("a", encoding="utf-8") as fh:
                fh.write(row)
        return self.decisions_path

    def render_session_prompt(
        self,
        *,
        manual_path: Path,
        trigger_summary: str,
        channel: str,
        thread_history: list[str] | None = None,
    ) -> str:
        """Build a fresh short-lived session prompt seeded with manual, `PM_STATE.md`, and trigger."""
        manual_text = manual_path.read_text(encoding="utf-8") if manual_path.is_file() else ""
        state_text = self.read_state()
        parts = [
            "=== PM AGENT OPERATING MANUAL ===",
            manual_text.strip(),
            "",
            f"=== SHARED MEMORY ({self.state_path}) ===",
            state_text.strip(),
            "",
            f"=== MEMORY PATHS (channel={channel}) ===",
            f"- PM_STATE: {self.state_path}",
            f"- EPISODIC_LOG: {self.log_path()}",
            f"- ROADMAP: {self.roadmap_path}",
            f"- DECISIONS: {self.decisions_path}",
        ]
        if thread_history:
            parts.extend(["", "=== RECENT THREAD MESSAGES ===", *thread_history])
        parts.extend(["", "=== CURRENT TRIGGER ===", trigger_summary.strip()])
        return "\n".join(parts) + "\n"

    @staticmethod
    def _atomic_write(path: Path, content: str) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp_name, path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
