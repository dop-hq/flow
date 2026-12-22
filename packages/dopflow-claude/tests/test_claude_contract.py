"""The claude adapter meets the RunnerAdapter contract kit (`dopflow.testing`), run with recorded
output of `claude -p`."""

from __future__ import annotations

from pathlib import Path

import pytest

from dopflow.testing import CONTRACT_CHECKS, Recording, RunnerContractCase, check_runner_contract
from dopflow.testing.runner_contract import check_merges_extra_settings
from dopflow_claude.harness import ClaudeHarness

FIXTURES = Path(__file__).parent / "fixtures"

CASE = RunnerContractCase(
    name="claude",
    make_adapter=lambda spawner, _tmp: ClaudeHarness(spawner=spawner),
    ok=Recording.from_file(FIXTURES / "claude_ok.jsonl"),
    limit=Recording.from_file(FIXTURES / "claude_limit.jsonl", returncode=1),
    cumulative_totals=True,
)


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda check: check.__name__)
def test_claude_meets_the_runner_contract(check, tmp_path: Path) -> None:
    check(CASE, tmp_path)


def test_check_runner_contract_runs_every_check(tmp_path: Path) -> None:
    check_runner_contract(CASE, tmp_path)


def test_the_kit_catches_claude_dropping_the_settings_it_claims_to_merge(tmp_path: Path) -> None:
    class Dropping(ClaudeHarness):
        def prepare(self, req):  # type: ignore[no-untyped-def]
            return super().prepare(req.model_copy(update={"settings_files": [], "hooks": {}}))

    dropping = RunnerContractCase(
        name="dropping",
        make_adapter=lambda spawner, _tmp: Dropping(spawner=spawner),
        ok=CASE.ok,
        limit=CASE.limit,
        cumulative_totals=True,
    )
    with pytest.raises(AssertionError, match="settings"):
        check_merges_extra_settings(dropping, tmp_path / "merge")
