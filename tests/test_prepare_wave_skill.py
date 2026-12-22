"""Checks for the prepare-wave Claude skill."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / ".claude" / "skills" / "prepare-wave" / "SKILL.md"
PM_MANUAL = ROOT / "docs" / "recipes" / "pm-agent-manual.md"


def _read_skill() -> tuple[dict[str, object], str]:
    text = SKILL.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.DOTALL)
    assert match is not None, "SKILL.md must start with YAML frontmatter"
    frontmatter = yaml.safe_load(match.group(1))
    assert isinstance(frontmatter, dict)
    return frontmatter, match.group(2)


def test_prepare_wave_skill_exists_with_frontmatter() -> None:
    assert SKILL.is_file()
    frontmatter, body = _read_skill()
    assert frontmatter.get("name") == "prepare-wave"
    description = frontmatter.get("description")
    assert isinstance(description, str) and description.strip()
    assert body.strip()


def test_prepare_wave_lists_every_ready_task_and_verdict() -> None:
    _, body = _read_skill()
    lower = body.lower()
    assert "ready" in lower
    assert "dispatch-ready" in lower
    assert "reason" in lower
    assert "backlog task list" in body
    assert "--status Ready" in body


def test_prepare_wave_flags_unruled_open_questions_and_points() -> None:
    _, body = _read_skill()
    lower = body.lower()
    assert "open question" in lower
    assert "open point" in lower
    assert "ruling" in lower


def test_prepare_wave_moves_non_ready_tasks_to_todo_with_comment_and_starts_no_run() -> None:
    _, body = _read_skill()
    assert "BACKLOG_CWD=" in body
    assert "workflow YAML" in body
    assert "tasks.options.board" in body
    assert "backlog task edit" in body
    assert '--status "To Do"' in body
    assert "--comment" in body
    assert "no run" in body.lower() or "start no" in body.lower() or "never start" in body.lower()


def test_prepare_wave_references_pm_manual_without_copying_dispatch_ready_definition() -> None:
    _, body = _read_skill()
    manual = PM_MANUAL.read_text(encoding="utf-8")
    assert "- **dispatch-ready**:" in manual
    assert "docs/recipes/pm-agent-manual.md" in body
    assert "dispatch-ready" in body

    # The skill points at the PM manual's definition and keeps no copy of its checklist.
    lower = body.lower()
    copied_phrases = (
        "complete acceptance criteria",
        "met dependencies",
        "zero open questions",
        "active milestone",
        "active lanes",
        "non-goal",
    )
    for phrase in copied_phrases:
        assert phrase not in lower, f"SKILL.md must not copy {phrase!r} from pm-agent-manual.md"


def test_prepare_wave_uses_present_tense_without_task_ids() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert not re.search(r"\bTASK-\d+\b", text), "SKILL.md must not reference specific task IDs"


def test_prepare_wave_sets_security_label_from_security_criteria() -> None:
    _, body = _read_skill()
    lower = body.lower()
    assert "prompts/security-review.md" in body
    assert "`security`" in body
    for term in (
        "outside the process",
        "slack",
        "environment",
        "secrets",
        "tokens",
        "authentication",
        "authorisation",
        "permissions",
        "socket",
        "sandboxing",
        "lane bounds",
        "path traversal",
        "command injection",
    ):
        assert term in lower, f"SKILL.md must cover security criterion {term!r}"


def test_prepare_wave_sets_and_adjusts_tier_labels() -> None:
    _, body = _read_skill()
    assert "`tier:*`" in body
    for tier in ("tier:mechanical", "tier:standard", "tier:reasoning"):
        assert tier in body
    assert "--add-label" in body
    assert "--remove-label" in body


def test_prepare_wave_comments_every_label_change_with_reason() -> None:
    _, body = _read_skill()
    lower = body.lower()
    assert "--comment" in body
    assert "--comment-author prepare-wave" in body
    assert "revert" in lower
    assert "set" in lower and "change" in lower and "remove" in lower
    assert re.search(r"every label.*comment|comment.*every label", lower) is not None


def test_prepare_wave_records_rulings_as_notes() -> None:
    _, body = _read_skill()
    assert "--append-notes" in body
    assert "not as a comment" in body
