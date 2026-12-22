"""The RunnerAdapter contract kit (`dopflow.testing`), run for the fake adapter the engine tests use.
Each adapter distribution runs the kit with recorded output of its runner in its own tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from dopflow.testing import (
    CONTRACT_CHECKS,
    FakeRunnerAdapter,
    Recording,
    RecordingSpawner,
    RunnerContractCase,
    check_runner_contract,
    fake_runner_lines,
)
from dopflow.testing.runner_contract import (
    check_declares_its_capabilities,
    check_ends_limit_on_a_usage_limit,
    check_merges_extra_settings,
    check_subtracts_prior_totals,
)

CASES = [
    RunnerContractCase(
        name="fake",
        make_adapter=lambda spawner, _tmp: FakeRunnerAdapter(spawner=spawner),
        ok=Recording(fake_runner_lines(tokens=900, cached_tokens=300, cost_usd=0.9)),
        limit=Recording(fake_runner_lines(limit=True), returncode=1),
        cumulative_totals=True,
    ),
]


@pytest.mark.parametrize("check", CONTRACT_CHECKS, ids=lambda check: check.__name__)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_adapter_meets_the_runner_contract(case: RunnerContractCase, check, tmp_path: Path) -> None:
    check(case, tmp_path)


def test_check_runner_contract_runs_every_check(tmp_path: Path) -> None:
    check_runner_contract(CASES[0], tmp_path)


def test_the_kit_catches_an_adapter_that_breaks_the_contract(tmp_path: Path) -> None:
    """An adapter that drops the sandbox, the withheld credentials or the prior totals fails."""

    class Careless(FakeRunnerAdapter):
        async def run(self, req, *, on_event=None):  # type: ignore[no-untyped-def]
            req = req.model_copy(update={"wrap_argv": None, "withheld_credentials": None, "prior_tokens": 0})
            return await super().run(req, on_event=on_event)

    case = RunnerContractCase(
        name="careless",
        make_adapter=lambda spawner, _tmp: Careless(spawner=spawner),
        ok=Recording(fake_runner_lines(tokens=900)),
        limit=Recording(fake_runner_lines(error="boom"), returncode=1),
        cumulative_totals=True,
    )
    failed = []
    for check in CONTRACT_CHECKS:
        try:
            check(case, tmp_path / check.__name__)
        except AssertionError:
            failed.append(check.__name__)
    assert failed == [
        "check_spawns_through_the_sandbox",
        "check_hands_withheld_credentials_to_the_spawner",
        "check_subtracts_prior_totals",
        "check_ends_limit_on_a_usage_limit",
    ]
    assert check_subtracts_prior_totals in CONTRACT_CHECKS and check_ends_limit_on_a_usage_limit in CONTRACT_CHECKS


def test_the_kit_catches_an_adapter_that_claims_to_merge_settings_and_drops_them(tmp_path: Path) -> None:
    """`merges_settings = True` on an adapter that ignores `settings_files` and `hooks` fails the kit,
    and so does a `merges_settings` that is no bool."""

    class Dropping(FakeRunnerAdapter):
        merges_settings = True

    case = RunnerContractCase(
        name="dropping",
        make_adapter=lambda spawner, _tmp: Dropping(spawner=spawner),
        ok=CASES[0].ok,
        limit=CASES[0].limit,
        cumulative_totals=True,
    )
    with pytest.raises(AssertionError, match="settings"):
        check_merges_extra_settings(case, tmp_path / "merge")

    class Vague(FakeRunnerAdapter):
        merges_settings = "yes"  # type: ignore[assignment]

    vague = RunnerContractCase(
        name="vague",
        make_adapter=lambda spawner, _tmp: Vague(spawner=spawner),
        ok=CASES[0].ok,
        limit=CASES[0].limit,
        cumulative_totals=True,
    )
    with pytest.raises(AssertionError, match="merges_settings is a bool"):
        check_declares_its_capabilities(vague, tmp_path / "caps")


def test_recording_spawner_cancels_after_the_given_lines(tmp_path: Path) -> None:
    import asyncio

    seen: list[str] = []
    spawner = RecordingSpawner(Recording(["a", "b", "c"]), cancel_after=2)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(spawner(["x"], cwd=tmp_path, env={}, on_line=seen.append))
    assert seen == ["a", "b"]


def test_the_kit_is_importable_outside_the_repo_without_a_test_framework(tmp_path: Path) -> None:
    import subprocess
    import sys

    probe = (
        "import sys, dopflow.testing as kit; "
        "assert 'pytest' not in sys.modules, 'the kit imports no test framework'; "
        "assert callable(kit.check_runner_contract); print(kit.__file__)"
    )
    argv = [sys.executable, "-I", "-c", probe]
    done = subprocess.run(argv, check=False, cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert Path(done.stdout.strip()).parts[-3:] == ("dopflow", "testing", "__init__.py")
    assert (Path(__file__).resolve().parents[1] / "src" / "dopflow" / "testing" / "__init__.py").is_file()
