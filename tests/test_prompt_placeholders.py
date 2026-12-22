"""Each prompt reads an output as latest value or full history, by what it needs."""

from pathlib import Path

from tracked_files import tracked

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"


def read(name: str) -> str:
    return (PROMPTS / name).read_text()


def test_fix_prompts_read_latest_findings() -> None:
    assert "{{repair.findings}}" in read("repair-base.md")
    assert "{{history.repair.findings}}" not in read("repair-base.md")
    assert "{{lane-repair.findings}}" in read("repair-lane.md")
    assert "{{history.lane-repair.findings}}" not in read("repair-lane.md")
    assert "{{review.findings}}" in read("implement.md")


def test_round_comparing_prompts_read_history() -> None:
    assert "{{history.review.findings}}" in read("review.md")
    assert "{{history.security.findings}}" in read("security-review.md")
    assert "{{history.review.findings}}" in read("commit-message.md")
    assert "{{history.repair.findings}}" in read("repair-review.md")
    assert "{{history.lane-repair.findings}}" in read("repair-lane-review.md")


def test_no_prompt_assumes_empty_list_on_first_attempt() -> None:
    for path in tracked("prompts/*.md"):
        text = path.read_text()
        assert "If the list below is non-empty" not in text, path.name
        assert "If the text below is non-empty, a reviewer" not in text, path.name
        assert "If the text is non-empty, fix" not in text, path.name
