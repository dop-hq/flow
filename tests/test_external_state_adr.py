"""ADR-0011 decides the external runtime state layout, key, override, lifecycle and migration (TASK-0250)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADR = ROOT / "docs" / "adr" / "0011-external-runtime-state.md"

_SECOND_SENTENCE = re.compile(r"[.!?] +[A-Z`]")
_LIST_NUMBER = re.compile(r"^\s*\d+\. ")
_CODE_SPAN = re.compile(r"`[^`]*`")
_LINK_TARGET = re.compile(r"\]\([^)]*\)")


def _text() -> str:
    assert ADR.is_file(), f"Missing {ADR}"
    return ADR.read_text(encoding="utf-8")


def test_adr_is_registered_and_one_sentence_per_line() -> None:
    assert "adr/0011-external-runtime-state.md" in (ROOT / "zensical.toml").read_text(encoding="utf-8")
    assert "0011-external-runtime-state.md" in (ROOT / "README.md").read_text(encoding="utf-8")
    fenced = False
    for line in _text().splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced and line.strip() and not line.startswith(("#", "|")):
            bare = _LINK_TARGET.sub("]", _CODE_SPAN.sub("x", _LIST_NUMBER.sub("", line)))
            assert not _SECOND_SENTENCE.search(bare), f"more than one sentence: {line}"


def test_adr_decides_layout_key_and_override() -> None:
    adr = _text()
    for required in ("XDG_STATE_HOME", "~/.local/state/dopflow", "DOPFLOW_STATE_DIR", "paths.state", "<repo-key>",
                     "--git-common-dir", "repo.json", "dop state path", "--runs-dir", "examples/yard-tui.toml"):
        assert required in adr, f"ADR-0011 missing {required!r}"


def test_adr_specifies_cleanup_lifecycle_aligned_with_prune() -> None:
    adr = _text()
    for required in ("TASK-0199", "dop prune --orphans", "dop prune --all", "dop prune --worktrees", "orphaned",
                     "relocate_lanes", "--only-published", "never deletes"):
        assert required in adr, f"ADR-0011 missing {required!r}"


def test_adr_covers_tracked_config_and_migration() -> None:
    adr = _text()
    for required in (".git/info/exclude", ".gitignore", "dop state migrate", ".dopflow/runs", ".dopflow/worktrees",
                     "legacy", "--dry-run", "idempotent"):
        assert required in adr, f"ADR-0011 missing {required!r}"
