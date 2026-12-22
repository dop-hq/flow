"""ADR-0012 decides how an agent session learns dopflow's commands, backed by the spike's measurements (TASK-0253)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADR = ROOT / "docs" / "adr" / "0012-session-commands.md"
SPIKE = ROOT / "docs" / "spikes" / "session-commands.md"

_SECOND_SENTENCE = re.compile(r"[.!?] +[A-Z`]")
_LIST_NUMBER = re.compile(r"^\s*\d+\. ")
_CODE_SPAN = re.compile(r"`[^`]*`")
_LINK_TARGET = re.compile(r"\]\([^)]*\)")


def _read(path: Path) -> str:
    assert path.is_file(), f"Missing {path}"
    return path.read_text(encoding="utf-8")


def _tasks_in(text: str) -> set[str]:
    return set(re.findall(r"TASK-\d{4}", text))


def test_adr_is_registered_and_one_sentence_per_line() -> None:
    assert "adr/0012-session-commands.md" in _read(ROOT / "zensical.toml")
    assert "0012-session-commands.md" in _read(ROOT / "README.md")
    fenced = False
    for line in _read(ADR).splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced and line.strip() and not line.startswith(("#", "|")):
            bare = _LINK_TARGET.sub("]", _CODE_SPAN.sub("x", _LIST_NUMBER.sub("", line)))
            assert not _SECOND_SENTENCE.search(bare), f"more than one sentence: {line}"


def test_spike_records_each_option_on_both_harnesses() -> None:
    spike = _read(SPIKE)
    for option in ("prompt fragment", "skill", "MCP", "the command itself"):
        assert option in spike, f"spike does not cover {option!r}"
    for required in ("claude", "agy", "failed", "first request", "legacy", "--plugin-dir", "mcp_config.json"):
        assert required in spike, f"spike missing {required!r}"
    assert re.search(r"\|\s*arm\s*\|", spike), "spike has no per-option result table"


def test_adr_compares_the_four_options_and_checks_the_premises() -> None:
    adr = _read(ADR)
    for required in ("**P1", "**P4", "**P5", "Prompt", "Skill", "MCP", "The command itself",
                     "docs/spikes/session-commands.md"):
        assert required in adr, f"ADR-0012 missing {required!r}"


def test_adr_names_the_way_for_outputs_board_writes_and_parking() -> None:
    adr = _read(ADR)
    for required in ("`dop output`", "`--text`", "`task.park`", "`dop board`", "`dop output --help`",
                     "{{dop.outputs}}", "declared.json"):
        assert required in adr, f"ADR-0012 missing {required!r}"


def test_adr_covers_the_unit_split() -> None:
    adr = _read(ADR)
    for required in ("`unit.packages`", "UnitPlan", "examples/prompts/unit-split.md", "check_plan"):
        assert required in adr, f"ADR-0012 missing {required!r}"


def test_adr_names_follow_up_tasks_and_the_spike_names_the_same_ones() -> None:
    adr = _read(ADR)
    follow_ups = _tasks_in(adr.split("## Consequences", 1)[1]) - {"TASK-0253"}
    assert len(follow_ups) >= 3, "ADR-0012 names fewer than three follow-up tasks"
    assert follow_ups <= _tasks_in(_read(SPIKE)) | _tasks_in(adr)
