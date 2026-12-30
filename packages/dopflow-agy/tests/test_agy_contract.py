"""The agy adapter meets the RunnerAdapter contract kit (`dopflow.testing`), run with recorded
output of `agy -p`."""

from __future__ import annotations

from pathlib import Path

import pytest

from dopflow.testing import CONTRACT_CHECKS, Recording, RunnerContractCase, check_runner_contract
from dopflow_agy.harness import AgyHarness

FIXTURES = Path(__file__).parent / "fixtures"

CASE = RunnerContractCase(
    name="agy",
    make_adapter=lambda spawner, tmp: AgyHarness(spawner=spawner, config_dir=tmp / "gemini"),
    ok=Recording.from_file(FIXTURES / "agy_resumed_2.jsonl"),  # its steps are a part of its result
    limit=Recording.from_file(FIXTURES / "agy_limit.jsonl", returncode=1),
    cumulative_totals=True,
)


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda check: check.__name__)
def test_agy_meets_the_runner_contract(check, tmp_path: Path) -> None:
    check(CASE, tmp_path)


def test_check_runner_contract_runs_every_check(tmp_path: Path) -> None:
    check_runner_contract(CASE, tmp_path)
