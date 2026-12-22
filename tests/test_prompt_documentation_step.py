from pathlib import Path

PROMPTS = Path(__file__).resolve().parent.parent / "prompts"


def test_implement_points_at_documentation_rules() -> None:
    text = (PROMPTS / "implement.md").read_text()
    assert "docs/contributing/documentation.md" in text
    assert "CHANGELOG.md" in text


def test_review_checks_documentation_table() -> None:
    text = (PROMPTS / "review.md").read_text()
    assert "Where a change is documented" in text
    assert "medium finding" in text
