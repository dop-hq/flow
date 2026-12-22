"""The router asks the runner adapter for its default model and its effort rules; it holds no
table or name check of its own."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

import dopflow.routing
import dopflow.scheduler
import dopflow.schema
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.protocols import RateWindow, RouteRequest, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.scheduler import accounts_cap
from dopflow.schema import PolicySpec, RouteOverride

SRC = Path(dopflow.routing.__file__).parent


class _Runner:
    """A runner adapter that declares its routing traits."""

    supports_subagents = False

    def __init__(
        self,
        name: str,
        *,
        default_model: str = "runner-default",
        fixed_suffix: str | None = None,
    ) -> None:
        self.name = name
        self.default_model = default_model
        self._fixed_suffix = fixed_suffix

    def fixes_effort(self, model: str) -> bool:
        return self._fixed_suffix is not None and model.endswith(self._fixed_suffix)

    def default_effort(self, tier: str | None) -> str | None:
        return {"standard": "runner-medium"}.get(tier or "")

    async def run(self, req: SessionRequest, *, on_event: object = None) -> SessionResult:
        raise AssertionError("not run")

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


@pytest.fixture
def runners() -> Iterator[None]:
    register_harness("payg", lambda: _Runner("payg", default_model="payg-large"))
    register_harness("subs", lambda: _Runner("subs", default_model="subs-mid", fixed_suffix="-fixed"))
    try:
        yield
    finally:
        unregister_harness("payg")
        unregister_harness("subs")


def test_router_takes_default_model_and_effort_from_the_adapter(runners: None) -> None:
    pol = PolicySpec.model_validate({"accounts": {"s": {"harness": "subs"}}, "routes": {"task": ["s"]}})
    router = PolicyRouter(pol)
    dec = router.preview(RouteRequest(kind="task", tier="standard"))
    assert (dec.account, dec.model, dec.effort) == ("s", "subs-mid", "runner-medium")

    # the adapter says the slug fixes the effort: no effort, even an explicit one
    fixed = router.preview(RouteRequest(kind="task", tier="standard", model_override="big-fixed", effort_override="max"))
    assert (fixed.model, fixed.effort) == ("big-fixed", None)
    free = router.preview(RouteRequest(kind="task", tier="standard", model_override="big", effort_override="max"))
    assert (free.model, free.effort) == ("big", "max")


def test_router_without_an_installed_adapter_still_resolves_a_model() -> None:
    router = PolicyRouter(PolicySpec.model_validate({"accounts": {"c": {"harness": "claude"}}}))
    dec = router.pick_with_override(RouteRequest(kind="task", tier="standard"), "no-such-runner", reserve=False)
    assert (dec.harness, dec.model, dec.effort, dec.account) == ("no-such-runner", "default", None, None)


def test_explicit_harness_without_account_resolves_its_default_model(runners: None) -> None:
    router = PolicyRouter(PolicySpec.model_validate({"accounts": {"c": {"harness": "claude"}}}))
    dec = router.pick_with_override(RouteRequest(kind="task", tier="standard"), "payg", reserve=False)
    assert (dec.harness, dec.model, dec.effort, dec.account) == ("payg", "payg-large", "runner-medium", None)
    req = RouteRequest(kind="task", tier="reasoning")
    assert router.pick(req).account == "c"
    assert router.pick_with_override(req.model_copy(update={"model_override": "big"}), "payg").model == "big"


def test_router_and_scheduler_keep_opt_in_accounts_out_of_automatic_routes(runners: None) -> None:
    pol = PolicySpec.model_validate(
        {
            "accounts": {
                "p": {"harness": "payg", "opt_in": True, "max_concurrent": 5},
                "s": {"harness": "subs", "max_concurrent": 2},
            },
        }
    )
    router = PolicyRouter(pol)
    req = RouteRequest(kind="task", tier="standard")
    assert router.candidates_for(req) == ["s"]
    assert router.pick(req).account == "s"
    explicit = router.pick_with_override(req, "payg", reserve=False)
    assert (explicit.account, explicit.model) == ("p", "payg-large")
    assert router.block_of("p") == (False, None, None)

    assert accounts_cap(router) == 2
    assert accounts_cap(router, "payg") == 5
    allowed = PolicyRouter(pol, route_override=RouteOverride.parse(pol, allow_harnesses=["payg"]))
    assert allowed.candidates_for(req) == ["p", "s"]
    assert accounts_cap(allowed) == 7


def test_core_modules_name_no_runner() -> None:
    """The router, scheduler and validation keep no table of models per harness and compare no
    harness name with a literal."""
    for module in (dopflow.routing, dopflow.scheduler, dopflow.schema):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "DEFAULT_HARNESS_MODELS" not in source, module.__name__
        assert not re.search(r"harness\w*\s*[!=]=\s*['\"]", source), module.__name__
    agy_rule = re.compile(r"orchestrator\|-\(\?:low")
    holders = [p.name for p in SRC.rglob("*.py") if agy_rule.search(p.read_text(encoding="utf-8"))]
    assert holders == []
