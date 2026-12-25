from datetime import datetime

import pytest
from pydantic import ValidationError

from dopflow.protocols import RateWindow
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, StopThresholds


def _at(*when: int) -> float:
    return datetime(*when).timestamp()


def test_a_date_override_holds_through_its_whole_day() -> None:
    stop = StopThresholds.model_validate(
        {"five_hour": 0.88, "seven_day": 0.99, "overrides": [{"five_hour": 99, "until": "2026-12-27"}]}
    )
    assert stop.at(_at(2026, 12, 27, 23, 59)) == (0.99, 0.99)
    assert stop.at(_at(2026, 12, 28)) == (0.88, 0.99)


def test_a_time_override_ends_at_that_time_and_a_later_entry_wins() -> None:
    stop = StopThresholds.model_validate(
        {
            "overrides": [
                {"five_hour": 0.99, "seven_day": 0.95, "until": "2026-12-27T18:00:00"},
                {"five_hour": 0.5, "until": "2026-12-26"},
            ]
        }
    )
    assert stop.at(_at(2026, 12, 26, 12)) == (0.5, 0.95)
    assert stop.at(_at(2026, 12, 27, 17, 59)) == (0.99, 0.95)
    assert stop.at(_at(2026, 12, 27, 18)) == (0.92, 0.92)


def test_a_midnight_time_does_not_include_its_day() -> None:
    stop = StopThresholds.model_validate({"overrides": [{"five_hour": 0.99, "until": "2026-12-28T00:00:00"}]})
    assert stop.at(_at(2026, 12, 28)) == (0.92, 0.92)


@pytest.mark.parametrize(
    "override",
    [{"until": "2026-12-27"}, {"five_hour": 0.99}, {"five_hour": 101, "until": "2026-12-27"}],
)
def test_an_override_needs_a_window_an_end_and_a_valid_threshold(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        StopThresholds.model_validate({"overrides": [override]})


def test_the_router_applies_the_override_until_it_ends() -> None:
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "claude-sub": {
                    "harness": "claude",
                    "stop_at": {"five_hour": 0.88, "overrides": [{"five_hour": 0.99, "until": "2026-12-27"}]},
                }
            }
        }
    )
    now = [_at(2026, 12, 27, 12)]
    router = PolicyRouter(policy, clock=lambda: now[0])

    def status() -> tuple[bool, float]:
        window = RateWindow(five_hour_util=0.95, five_hour_resets_at=int(now[0]) + 3600)
        router.report_rate("claude-sub", window)
        (account,) = router.account_statuses(probe=False)
        return account.blocked, account.stop_five_hour

    assert status() == (False, 0.99)
    now[0] = _at(2026, 12, 28, 12)
    assert status() == (True, 0.88)
