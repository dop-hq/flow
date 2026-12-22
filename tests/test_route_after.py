"""Conditional per-account route branches (`after:`): a route selects different accounts (and
optionally a different preference) depending on which account ran the preceding agent node of
another route kind in the same run."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from pydantic import ValidationError
from test_engine_and_cli import FakeHarness
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.engine.plan import build_plan
from dopflow.journal import EventJournal, NodeStartedEvent, RouteFallbackEvent
from dopflow.json_schema import json_schema
from dopflow.protocols import (
    EventCallback,
    RateWindow,
    RouteRequest,
    SessionRequest,
    SessionResult,
    Task,
)
from dopflow.routing import PolicyRouter, impl_model_of
from dopflow.run_read import read_workflow
from dopflow.scheduler import Scheduler
from dopflow.schema import PolicySpec, RouteOverride, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider
from dopflow.validation import validate_policy

NOW = 1_700_000_000.0


def _accounts() -> dict[str, dict[str, Any]]:
    return {
        "claude-sub": {
            "harness": "claude",
            "models": {
                "task": {"standard": "sonnet-medium"},
                "review": {"standard": "opus-medium"},
            },
        },
        "agy-gemini": {
            "harness": "agy",
            "models": {
                "task": {"standard": "gemini-4-neon-medium"},
                "review": {"standard": "gemini-4-neon-medium"},
            },
        },
        "agy-claude": {
            "harness": "agy",
            "models": {
                "review": {"standard": "claude-opus-5-5-medium"},
            },
        },
    }


def _policy(review_route: Any, *, task_accounts: list[str] | None = None, prefer: str = "order") -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": _accounts(),
            "routes": {
                "task:standard": {"accounts": task_accounts or ["agy-gemini", "claude-sub"], "prefer": "order"},
                "review": review_route,
            },
            "policy": {"prefer": prefer},
        }
    )


def _router(spec: PolicySpec, *, route_override: RouteOverride | None = None) -> PolicyRouter:
    return PolicyRouter(spec, clock=lambda: NOW, adapter_of=lambda harness: None, route_override=route_override)


# ------------------------------------------------------------------ schema & validation


def test_after_accepts_account_list_or_mapping() -> None:
    spec = _policy(
        {
            "accounts": ["claude-sub", "agy-gemini"],
            "prefer": "order",
            "after": {
                "agy-gemini": ["agy-claude", "claude-sub"],
                "claude-sub": {"accounts": ["agy-gemini"], "prefer": "most-headroom"},
            },
        }
    )
    review = spec.routes["review"]
    assert review.after["agy-gemini"].accounts == ["agy-claude", "claude-sub"]
    assert review.after["agy-gemini"].prefer is None
    assert review.after["claude-sub"].accounts == ["agy-gemini"]
    assert review.after["claude-sub"].prefer == "most-headroom"


def test_after_rejects_unknown_accounts_empty_list_and_nested_after() -> None:
    accounts = _accounts()
    with pytest.raises(ValidationError, match="unknown account 'ghost'"):
        PolicySpec.model_validate(
            {
                "accounts": accounts,
                "routes": {"review": {"accounts": ["claude-sub"], "after": {"ghost": ["agy-claude"]}}},
            }
        )
    with pytest.raises(ValidationError, match="unknown account 'ghost'"):
        PolicySpec.model_validate(
            {
                "accounts": accounts,
                "routes": {"review": {"accounts": ["claude-sub"], "after": {"agy-gemini": ["ghost"]}}},
            }
        )
    with pytest.raises(ValidationError, match="at least one account"):
        PolicySpec.model_validate(
            {
                "accounts": accounts,
                "routes": {"review": {"accounts": ["claude-sub"], "after": {"agy-gemini": []}}},
            }
        )
    with pytest.raises(ValidationError, match="Extra inputs"):
        PolicySpec.model_validate(
            {
                "accounts": accounts,
                "routes": {
                    "review": {
                        "accounts": ["claude-sub"],
                        "after": {"agy-gemini": {"accounts": ["agy-claude"], "after": {"claude-sub": ["agy-claude"]}}},
                    }
                },
            }
        )


def test_validate_policy_checks_models_and_opt_in_in_after_branches() -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "implement": {"type": "agent", "requires": "llm(task:{{task.tier}})", "prompt": "do it"},
                "review": {"type": "agent", "requires": "llm(review:{{task.tier}})", "prompt": "check it"},
            },
            "flows": {"build": [{"use": "implement"}, {"use": "review"}]},
        }
    )
    # agy-claude has review:standard but not review:reasoning -> error
    accounts = _accounts()
    accounts["claude-sub"]["models"]["task"]["reasoning"] = "sonnet-high"
    accounts["claude-sub"]["models"]["review"]["reasoning"] = "opus-high"
    accounts["agy-gemini"]["models"]["task"]["reasoning"] = "gemini-4-neon-high"
    accounts["agy-gemini"]["models"]["review"]["reasoning"] = "gemini-4-neon-high"
    accounts["agy-claude"]["opt_in"] = True
    spec = PolicySpec.model_validate(
        {
            "accounts": accounts,
            "routes": {
                "task:standard": ["agy-gemini", "claude-sub"],
                "task:reasoning": ["agy-gemini", "claude-sub"],
                "review": {
                    "accounts": ["claude-sub", "agy-gemini"],
                    "after": {"agy-gemini": ["agy-claude"]},
                },
            },
        }
    )
    report = validate_policy(wf, spec)
    assert any("agy-claude" in err and "reasoning" in err for err in report.errors), report.errors
    # agy-claude IS listed in an after branch, so it must NOT trigger the unused opt_in warning
    assert not any("opt_in and no route lists it" in warn for warn in report.warnings), report.warnings


# ------------------------------------------------------------------ router


def test_router_picks_after_branch_and_respects_prefer_precedence() -> None:
    spec = _policy(
        {
            "accounts": ["claude-sub", "agy-gemini"],
            "prefer": "least-busy",
            "after": {
                "agy-gemini": ["agy-claude", "claude-sub"],
                "claude-sub": {"accounts": ["agy-gemini", "claude-sub"], "prefer": "most-headroom"},
            },
        },
        prefer="least-headroom",
    )
    router = _router(spec)

    # No prior account -> default route
    d_none = router.preview(RouteRequest(kind="review", tier="standard"))
    assert d_none.account == "claude-sub"
    assert d_none.route == "review"
    assert d_none.prefer == "least-busy"

    # After agy-gemini -> list branch inherits route.prefer
    d_gem = router.preview(RouteRequest(kind="review", tier="standard", after_account="agy-gemini"))
    assert d_gem.account == "agy-claude"
    assert d_gem.route == "review (after agy-gemini)"
    assert d_gem.prefer == "least-busy"

    # After claude-sub -> mapping branch overrides prefer
    d_cl = router.preview(RouteRequest(kind="review", tier="standard", after_account="claude-sub"))
    assert d_cl.account == "agy-gemini"
    assert d_cl.route == "review (after claude-sub)"
    assert d_cl.prefer == "most-headroom"

    # Unmatched after_account -> default route
    d_other = router.preview(RouteRequest(kind="review", tier="standard", after_account="agy-claude"))
    assert d_other.account == "claude-sub"
    assert d_other.route == "review"

    # --prefer overrides branch.prefer
    override_prefer = RouteOverride.parse(spec, prefer="order")
    r_prefer = _router(spec, route_override=override_prefer)
    d_pref = r_prefer.preview(RouteRequest(kind="review", tier="standard", after_account="claude-sub"))
    assert d_pref.prefer == "order"

    # --route review=... replaces the route and bypasses after:
    override_route = RouteOverride.parse(spec, routes=["review=claude-sub"])
    r_route = _router(spec, route_override=override_route)
    d_ovr = r_route.preview(RouteRequest(kind="review", tier="standard", after_account="agy-gemini"))
    assert d_ovr.account == "claude-sub"
    assert d_ovr.route == "review"


def test_router_effective_routes_includes_after_branches() -> None:
    spec = _policy(
        {
            "accounts": ["claude-sub", "agy-gemini"],
            "prefer": "order",
            "after": {"agy-gemini": ["agy-claude", "claude-sub"]},
        }
    )
    router = _router(spec)
    rows = {r.key: r for r in router.effective_routes()}
    assert "review" in rows
    assert "review (after agy-gemini)" in rows
    assert rows["review (after agy-gemini)"].accounts == ["agy-claude", "claude-sub"]
    assert rows["review (after agy-gemini)"].prefer == "order"

    # When --route replaces review, its after branches are not shown
    override = RouteOverride.parse(spec, routes=["review=claude-sub"])
    rows_ovr = {r.key: r for r in _router(spec, route_override=override).effective_routes()}
    assert "review" in rows_ovr
    assert "review (after agy-gemini)" not in rows_ovr


def test_router_respects_opt_in_in_after_branch() -> None:
    accounts = _accounts()
    accounts["agy-claude"]["opt_in"] = True
    spec = PolicySpec.model_validate(
        {
            "accounts": accounts,
            "routes": {
                "task:standard": ["agy-gemini"],
                "review": {
                    "accounts": ["claude-sub"],
                    "after": {"agy-gemini": ["agy-claude"]},
                },
            },
        }
    )
    req = RouteRequest(kind="review", tier="standard", after_account="agy-gemini")
    refused = _router(spec).preview(req)
    assert refused.refused
    assert "--allow-harness agy" in (refused.reason or "")

    allowed = _router(spec, route_override=RouteOverride.parse(spec, allow_harnesses=["agy"])).preview(req)
    assert not allowed.refused
    assert allowed.account == "agy-claude"


# ------------------------------------------------------------------ engine & resume


def _workflow_with_reviews() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "paired-review",
            "entry": "build",
            "modules": {
                "implement": {
                    "type": "agent",
                    "requires": "llm(task:standard)",
                    "access": "worktree-write",
                    "prompt": "implement {{task.id}}",
                },
                "review": {
                    "type": "agent",
                    "requires": "llm(review:standard)",
                    "access": "read-only",
                    "session": "fresh",
                    "prompt": "review {{task.id}}",
                    "outputs": ["review.findings"],
                },
                "security-review": {
                    "type": "agent",
                    "requires": "llm(review:standard)",
                    "access": "read-only",
                    "session": "fresh",
                    "prompt": "sec review {{task.id}}",
                    "outputs": ["security.findings"],
                },
            },
            "flows": {
                "build": [
                    {"use": "implement"},
                    {
                        "use": "review",
                        "on_findings": {"goto": "implement", "session": "resume", "max": 2, "exhausted": "pass"},
                    },
                    {"use": "security-review"},
                ]
            },
        }
    )


def test_engine_routes_review_and_security_review_by_implementer_account(tmp_path: Path) -> None:
    wf = _workflow_with_reviews()
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {"agy-gemini": ["agy-claude"]},
        },
        task_accounts=["agy-gemini"],
    )
    router = _router(spec)

    # First review returns one finding -> loops back to implement (resumes agy-gemini) -> second review passes
    review_calls = 0

    def _json(data: dict[str, Any]) -> str:
        return f"```json\n{json.dumps(data)}\n```"

    async def _run_agy(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        nonlocal review_calls
        if "sec review" in req.prompt:
            return SessionResult(ok=True, session_id="sec-1", text=_json({"security.findings": []}))
        if "review" in req.prompt:
            review_calls += 1
            if review_calls == 1:
                return SessionResult(
                    ok=True,
                    session_id="rev-1",
                    text=_json({"review.findings": [{"id": "F1", "severity": "high", "body": "fix it"}]}),
                )
            return SessionResult(ok=True, session_id="rev-2", text=_json({"review.findings": []}))
        return SessionResult(ok=True, session_id=req.resume_session_id or "impl-1", text="done")

    async def _run_claude(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(
            ok=True, session_id="cl-1", text=_json({"review.findings": [], "security.findings": []})
        )

    agy = FakeHarness("agy", handler=_run_agy)
    claude = FakeHarness("claude", handler=_run_claude)
    runs_dir = tmp_path / "runs"
    ws_prov = FakeWorkspaceProvider(tmp_path / "lanes", shared=False)
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=router,
        workspace=ws_prov,
        harness_factory=lambda name: agy if name == "agy" else claude,
    )

    res = asyncio.run(engine.run(only_task="TASK-1"))
    assert res.ok, res.error

    journal = EventJournal(runs_dir / res.run_id)
    started = [ev for ev in journal.read_events() if isinstance(ev, NodeStartedEvent)]
    by_node = [(ev.node_id, ev.account, ev.route) for ev in started]
    assert by_node == [
        ("build/implement", "agy-gemini", "task:standard"),
        ("build/review", "agy-claude", "review (after agy-gemini)"),
        ("build/implement", "agy-gemini", "task:standard"),
        ("build/review", "agy-claude", "review (after agy-gemini)"),
        ("build/security-review", "agy-claude", "review (after agy-gemini)"),
    ]


def test_engine_does_not_use_agy_claude_when_claude_sub_implements(tmp_path: Path) -> None:
    wf = _workflow_with_reviews()
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {"agy-gemini": ["agy-claude"]},
        },
        task_accounts=["claude-sub"],
    )
    router = _router(spec)
    agy = FakeHarness("agy")

    async def _run_claude(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if "sec review" in req.prompt:
            return SessionResult(ok=True, session_id="sec-1", text='```json\n{"security.findings": []}\n```')
        if "review" in req.prompt:
            return SessionResult(ok=True, session_id="rev-1", text='```json\n{"review.findings": []}\n```')
        return SessionResult(ok=True, session_id="impl-1", text="done")

    claude = FakeHarness("claude", handler=_run_claude)
    runs_dir = tmp_path / "runs"
    ws_prov = FakeWorkspaceProvider(tmp_path / "lanes", shared=False)
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=router,
        workspace=ws_prov,
        harness_factory=lambda name: agy if name == "agy" else claude,
    )

    res = asyncio.run(engine.run(only_task="TASK-2"))
    assert res.ok, res.error

    journal = EventJournal(runs_dir / res.run_id)
    started = [ev for ev in journal.read_events() if isinstance(ev, NodeStartedEvent)]
    assert [(ev.node_id, ev.account, ev.route) for ev in started] == [
        ("build/implement", "claude-sub", "task:standard"),
        ("build/review", "claude-sub", "review"),
        ("build/security-review", "claude-sub", "review"),
    ]


def test_engine_preserves_after_account_across_resume(tmp_path: Path) -> None:
    wf = _workflow_with_reviews()
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {"agy-gemini": ["agy-claude"]},
        },
        task_accounts=["agy-gemini"],
    )
    runs_dir = tmp_path / "runs"
    ws_prov = FakeWorkspaceProvider(tmp_path / "lanes", shared=False)

    # First run: implement succeeds, review is interrupted (cancelled) before finishing
    async def _cancel_review(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if "review" in req.prompt:
            raise asyncio.CancelledError
        return SessionResult(ok=True, session_id="impl-1", text="done")

    agy1 = FakeHarness("agy", handler=_cancel_review)
    claude = FakeHarness("claude")
    engine1 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=_router(spec),
        workspace=ws_prov,
        harness_factory=lambda name: agy1 if name == "agy" else claude,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(engine1.run(only_task="TASK-3"))

    run_dirs = list(runs_dir.iterdir())
    assert len(run_dirs) == 1
    run_id = run_dirs[0].name

    # Second run (resume): implement replays from journal, review and security-review run and must still pick agy-claude
    async def _pass_all(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if "sec review" in req.prompt:
            return SessionResult(ok=True, session_id="sec-1", text='```json\n{"security.findings": []}\n```')
        if "review" in req.prompt:
            return SessionResult(ok=True, session_id="rev-2", text='```json\n{"review.findings": []}\n```')
        return SessionResult(ok=True, session_id="impl-1", text="done")

    agy2 = FakeHarness("agy", handler=_pass_all)
    engine2 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=_router(spec),
        workspace=ws_prov,
        harness_factory=lambda name: agy2 if name == "agy" else claude,
    )
    res2 = asyncio.run(engine2.run(only_task="TASK-3", run_id=run_id))
    assert res2.ok, res2.error

    journal = EventJournal(runs_dir / run_id)
    started = [ev for ev in journal.read_events() if isinstance(ev, NodeStartedEvent)]
    review_starts = [(ev.node_id, ev.account, ev.route) for ev in started if "review" in ev.node_id]
    assert review_starts[-2:] == [
        ("build/review", "agy-claude", "review (after agy-gemini)"),
        ("build/security-review", "agy-claude", "review (after agy-gemini)"),
    ]


# ------------------------------------------------------------------ dop plan


def test_dop_plan_shows_after_branches_and_previews_paired_review(tmp_path: Path) -> None:
    wf_path = tmp_path / "wf.yaml"
    wf_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "t",
                "entry": "build",
                "modules": {
                    "implement": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do"},
                    "review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "check"},
                },
                "flows": {"build": [{"use": "implement"}, {"use": "review"}]},
            }
        ),
        encoding="utf-8",
    )
    pol_path = tmp_path / "policy.yaml"
    pol_path.write_text(
        yaml.safe_dump(
            {
                "accounts": _accounts(),
                "routes": {
                    "task:standard": {"accounts": ["agy-gemini", "claude-sub"], "prefer": "order"},
                    "review": {
                        "accounts": ["claude-sub"],
                        "prefer": "order",
                        "after": {"agy-gemini": ["agy-claude"]},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        app,
        ["plan", str(wf_path), "--policy", str(pol_path)],
        env={"COLUMNS": "400"},
    )
    assert res.exit_code == 0, res.output
    assert "review (after agy-gemini)" in res.output
    # Verify the Planned Nodes walk itself actually routed build/review to agy-claude
    wf = WorkflowSpec.model_validate(yaml.safe_load(wf_path.read_text(encoding="utf-8")))
    spec = PolicySpec.model_validate(yaml.safe_load(pol_path.read_text(encoding="utf-8")))
    report = build_plan(wf, router=_router(spec))
    by_step = {f"{s.flow}/{s.step_id}": s for s in report.steps}
    assert by_step["build/implement"].account == "agy-gemini"
    assert by_step["build/review"].account == "agy-claude"
    assert by_step["build/review"].route == "review (after agy-gemini)"


def test_plan_unroutable_check_tracks_after_account_per_task() -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "implement": {"type": "agent", "requires": "llm(task:{{task.tier}})", "prompt": "do"},
                "review": {"type": "agent", "requires": "llm(review:{{task.tier}})", "prompt": "check"},
            },
            "flows": {"build": [{"use": "implement"}, {"use": "review"}]},
        }
    )
    task = Task(id="TASK-1", title="T", tier="standard")

    # 1. Default review route is valid, but after.agy-gemini holds only an opt_in account -> must report problem
    accounts_a = _accounts()
    accounts_a["agy-claude"]["opt_in"] = True
    spec_a = PolicySpec.model_validate(
        {
            "accounts": accounts_a,
            "routes": {
                "task:standard": {"accounts": ["agy-gemini"], "prefer": "order"},
                "review": {
                    "accounts": ["claude-sub"],
                    "prefer": "order",
                    "after": {"agy-gemini": ["agy-claude"]},
                },
            },
        }
    )
    report_a = build_plan(wf, router=_router(spec_a), task=task, check_tasks=[task])
    assert any("TASK-1" in p and "build/review" in p and "--allow-harness agy" in p for p in report_a.problems), (
        report_a.problems
    )

    # 2. Default review route holds only an opt_in account, but after.agy-gemini is free -> no false alarm
    accounts_b = _accounts()
    accounts_b["agy-claude"]["opt_in"] = True
    spec_b = PolicySpec.model_validate(
        {
            "accounts": accounts_b,
            "routes": {
                "task:standard": {"accounts": ["agy-gemini"], "prefer": "order"},
                "review": {
                    "accounts": ["agy-claude"],
                    "prefer": "order",
                    "after": {"agy-gemini": ["claude-sub"]},
                },
            },
        }
    )
    report_b = build_plan(wf, router=_router(spec_b), task=task, check_tasks=[task])
    assert report_b.problems == []


def test_plan_does_not_leak_history_across_switch_pool_or_split() -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "wave-test",
            "entry": "wave",
            "scheduler": {"land": "land"},
            "modules": {
                "split-units": {"type": "agent", "requires": "llm(task:standard)", "prompt": "split", "outputs": ["unit.packages"]},
                "classify": {"type": "exec", "cmd": "echo build", "outputs": [{"name": "classify.mode", "enum": ["build", "land-pr"]}]},
                "fetch-pr": {"type": "exec", "cmd": "echo fetch"},
                "implement": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do"},
                "review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "check"},
                "wave-review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "wave check"},
            },
            "flows": {
                "wave": [
                    {"id": "lanes", "type": "pool", "items": "wave.units", "split": "split-units", "run": "unit"},
                    {"use": "wave-review"},
                ],
                "unit": [
                    {"use": "classify"},
                    {"id": "route", "type": "switch", "by": "classify.mode", "cases": {"build": "build", "land-pr": "pr-land"}},
                ],
                "build": [{"use": "implement"}, {"use": "review"}],
                "pr-land": [{"use": "fetch-pr"}, {"use": "review"}],
                "land": [{"use": "fetch-pr"}],
            },
        }
    )
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {"agy-gemini": ["agy-claude"]},
        },
        task_accounts=["agy-gemini"],
    )
    report = build_plan(wf, router=_router(spec))
    by_step = {f"{s.flow}/{s.step_id}": s for s in report.steps}
    # Inside build: implement ran on agy-gemini -> review takes after.agy-gemini
    assert by_step["build/review"].account == "agy-claude"
    assert by_step["build/review"].route == "review (after agy-gemini)"
    # Inside pr-land: no prior agent node in that switch arm (neither split nor build leaks into it)
    assert by_step["pr-land/review"].account == "claude-sub"
    assert by_step["pr-land/review"].route == "review"
    # Wave-level node after pool: does not see unit accounts from inside the pool
    assert by_step["wave/wave-review"].account == "claude-sub"
    assert by_step["wave/wave-review"].route == "review"


def test_policy_json_schema_accepts_list_and_mapping_after_forms() -> None:
    policy_data = {
        "version": 1,
        "accounts": _accounts(),
        "routes": {
            "task:standard": ["agy-gemini", "claude-sub"],
            "review": {
                "accounts": ["claude-sub"],
                "prefer": "order",
                "fallback": ["agy-gemini"],
                "after": {
                    "agy-gemini": ["agy-claude", "claude-sub"],
                    "claude-sub": {"accounts": ["agy-gemini"], "fallback": ["claude-sub"], "prefer": "order"},
                },
            },
        },
    }
    errors = list(jsonschema.Draft202012Validator(json_schema("policy")).iter_errors(policy_data))
    assert errors == []


def test_scheduler_quota_check_includes_after_and_fallback_accounts(tmp_path: Path) -> None:
    wf = _workflow_with_reviews()
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {
                "agy-gemini": {
                    "accounts": ["agy-claude"],
                    "fallback": ["agy-gemini"],
                }
            },
        },
        task_accounts=["agy-gemini"],
    )
    router = _router(spec)
    # Block claude-sub and agy-gemini on quota, leaving only agy-claude (an after-branch account) free
    router.report_rate("claude-sub", RateWindow(status="allowed", five_hour_util=0.99, five_hour_resets_at=int(NOW) + 3600))
    router.report_rate("agy-gemini", RateWindow(status="allowed", five_hour_util=0.99, five_hour_resets_at=int(NOW) + 3600))

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=router,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name),
    )
    sched = Scheduler(engine, tasks=FakeTaskProvider([Task(id="TASK-1", title="T", tier="standard")]))
    usable = sched._usable_accounts()
    assert "agy-claude" in usable
    assert asyncio.run(sched._quota_allows_start()) is True


def test_route_override_star_and_serialization_and_harness_override() -> None:
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "fallback": ["agy-gemini"],
            "after": {"agy-gemini": {"accounts": ["agy-claude"], "fallback": ["agy-gemini"]}},
        }
    )
    # --route '*=claude-sub' bypasses after: and serializes without empty after/fallback
    override = RouteOverride.parse(spec, routes=["*=claude-sub"])
    dumped = override.model_dump(mode="json")
    assert "after" not in dumped["routes"]["*"]
    assert "fallback" not in dumped["routes"]["*"]

    r_ovr = _router(spec, route_override=override)
    dec = r_ovr.preview(RouteRequest(kind="review", tier="standard", after_account="agy-gemini"))
    assert dec.account == "claude-sub"
    assert not dec.fallback

    # --harness agy respects after-branch ordering (agy-claude before agy-gemini)
    dec_h = _router(spec).preview(
        RouteRequest(kind="review", tier="standard", after_account="agy-gemini"),
        harness_override="agy",
    )
    assert dec_h.account == "agy-claude"


# ------------------------------------------------------------------ fallback


def test_fallback_schema_and_validation() -> None:
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "fallback": ["agy-gemini"],
            "after": {
                "claude-sub": {
                    "accounts": ["agy-gemini"],
                    "fallback": ["claude-sub"],
                }
            },
        }
    )
    assert spec.routes["review"].fallback == ["agy-gemini"]
    assert spec.routes["review"].after["claude-sub"].fallback == ["claude-sub"]

    with pytest.raises(ValidationError, match="unknown account 'ghost'"):
        _policy({"accounts": ["claude-sub"], "fallback": ["ghost"]})

    with pytest.raises(ValidationError, match="unknown account 'ghost'"):
        _policy({"accounts": ["claude-sub"], "after": {"claude-sub": {"accounts": ["agy-gemini"], "fallback": ["ghost"]}}})


def test_router_uses_fallback_only_when_primary_unavailable() -> None:
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "most-headroom",
            "after": {
                "claude-sub": {
                    "accounts": ["agy-gemini"],
                    "fallback": ["claude-sub"],
                }
            },
        }
    )
    router = _router(spec)
    req = RouteRequest(kind="review", tier="standard", after_account="claude-sub")

    # Even when claude-sub has MORE headroom than agy-gemini, primary agy-gemini wins
    router.report_rate("agy-gemini", RateWindow(status="allowed", five_hour_util=0.80))
    router.report_rate("claude-sub", RateWindow(status="allowed", five_hour_util=0.10))
    dec_primary = router.preview(req)
    assert dec_primary.account == "agy-gemini"
    assert not dec_primary.fallback

    # When primary agy-gemini is blocked on quota, fallback claude-sub is chosen with fallback=True
    router.report_rate("agy-gemini", RateWindow(status="allowed", five_hour_util=0.95, five_hour_resets_at=int(NOW) + 600))
    dec_fb = router.preview(req)
    assert dec_fb.account == "claude-sub"
    assert dec_fb.fallback is True
    assert dec_fb.route == "review (after claude-sub)"
    assert dec_fb.reason and "agy-gemini" in dec_fb.reason


def test_engine_journals_and_logs_warning_when_fallback_is_used(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    wf = _workflow_with_reviews()
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {
                "claude-sub": {
                    "accounts": ["agy-gemini"],
                    "fallback": ["claude-sub"],
                }
            },
        },
        task_accounts=["claude-sub"],
    )
    router = _router(spec)
    # Block agy-gemini on quota so review after claude-sub must fall back to claude-sub
    router.report_rate("agy-gemini", RateWindow(status="allowed", five_hour_util=0.99, five_hour_resets_at=int(NOW) + 600))

    async def _run_claude(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if "sec review" in req.prompt:
            return SessionResult(ok=True, session_id="sec-1", text='```json\n{"security.findings": []}\n```')
        if "review" in req.prompt:
            return SessionResult(ok=True, session_id="rev-1", text='```json\n{"review.findings": []}\n```')
        return SessionResult(ok=True, session_id="impl-1", text="done")

    runs_dir = tmp_path / "runs"
    ws_prov = FakeWorkspaceProvider(tmp_path / "lanes", shared=False)
    engine = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=router,
        workspace=ws_prov,
        harness_factory=lambda name: FakeHarness(name, handler=_run_claude),
    )

    with caplog.at_level("WARNING"):
        res = asyncio.run(engine.run(only_task="TASK-4"))
    assert res.ok, res.error

    journal = EventJournal(runs_dir / res.run_id)
    fallbacks = [ev for ev in journal.read_events() if isinstance(ev, RouteFallbackEvent)]
    assert len(fallbacks) == 2
    assert fallbacks[0].node_id == "build/review"
    assert fallbacks[0].route == "review (after claude-sub)"
    assert fallbacks[0].account == "claude-sub"
    assert "agy-gemini" in fallbacks[0].reason
    assert any("fell back to 'claude-sub'" in rec.message for rec in caplog.records)
    assert any("fell back to 'claude-sub'" in w for w in res.state.warnings)


def test_dop_plan_shows_fallback_accounts(tmp_path: Path) -> None:
    wf_path = tmp_path / "wf.yaml"
    wf_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "t",
                "entry": "build",
                "modules": {
                    "implement": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do"},
                    "review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "check"},
                },
                "flows": {"build": [{"use": "implement"}, {"use": "review"}]},
            }
        ),
        encoding="utf-8",
    )
    pol_path = tmp_path / "policy.yaml"
    pol_path.write_text(
        yaml.safe_dump(
            {
                "accounts": _accounts(),
                "routes": {
                    "task:standard": {"accounts": ["claude-sub"], "prefer": "order"},
                    "review": {
                        "accounts": ["claude-sub"],
                        "prefer": "order",
                        "after": {
                            "claude-sub": {
                                "accounts": ["agy-gemini"],
                                "fallback": ["claude-sub"],
                            }
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        app,
        ["plan", str(wf_path), "--policy", str(pol_path)],
        env={"COLUMNS": "400"},
    )
    assert res.exit_code == 0, res.output
    assert "fallback: claude-sub" in res.output


# ------------------------------------------------------------------ read_workflow (dop-yard)


def test_read_workflow_exposes_after_and_fallback_routes(tmp_path: Path) -> None:
    wf_path = tmp_path / "wf.yaml"
    wf_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "t",
                "entry": "build",
                "modules": {
                    "implement": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do"},
                    "review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "check"},
                },
                "flows": {"build": [{"use": "implement"}, {"use": "review"}]},
            }
        ),
        encoding="utf-8",
    )
    pol_path = tmp_path / "policy.yaml"
    pol_path.write_text(
        yaml.safe_dump(
            {
                "accounts": _accounts(),
                "routes": {
                    "task:standard": ["agy-gemini", "claude-sub"],
                    "review": {
                        "accounts": ["claude-sub"],
                        "prefer": "order",
                        "fallback": ["agy-gemini"],
                        "after": {
                            "agy-gemini": {
                                "accounts": ["agy-claude", "claude-sub"],
                                "fallback": ["agy-gemini"],
                            },
                            "claude-sub": {
                                "accounts": ["agy-gemini"],
                                "fallback": ["claude-sub"],
                                "prefer": "most-headroom",
                            },
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    wf_read = read_workflow(wf_path, pol_path)
    review_tiers = wf_read.routes["review"].tiers
    assert len(review_tiers) == 1
    t = review_tiers[0]
    assert [a.account for a in t.accounts] == ["claude-sub"]
    assert [a.account for a in t.fallback] == ["agy-gemini"]
    assert set(t.after) == {"agy-gemini", "claude-sub"}
    assert [a.account for a in t.after["agy-gemini"].accounts] == ["agy-claude", "claude-sub"]
    assert [a.account for a in t.after["agy-gemini"].fallback] == ["agy-gemini"]
    assert t.after["agy-gemini"].prefer == "order"
    assert [a.account for a in t.after["claude-sub"].accounts] == ["agy-gemini"]
    assert [a.account for a in t.after["claude-sub"].fallback] == ["claude-sub"]
    assert t.after["claude-sub"].prefer == "most-headroom"


# ------------------------------------------------------------------ impl-model:<value> label (TASK-0315)


def test_impl_model_label_resolves_account_or_model_name() -> None:
    assert impl_model_of(["repo:dopflow", "impl-model:agy-gemini"]) == "agy-gemini"
    assert impl_model_of(["impl-model:gemini-4-neon-medium"]) == "gemini-4-neon-medium"
    assert impl_model_of(["repo:dopflow", "impl-model:"]) is None

    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {
                "agy-gemini": ["agy-claude"],
                "claude-sub": ["agy-gemini"],
            },
        }
    )
    router = _router(spec)

    # Account name in label
    d_acc = router.preview(RouteRequest(kind="review", tier="standard", after_account="agy-gemini"))
    assert d_acc.account == "agy-claude"
    assert d_acc.route == "review (after agy-gemini)"

    # Model name in label resolves to the account declaring that model
    d_mod = router.preview(RouteRequest(kind="review", tier="standard", after_account="gemini-4-neon-medium"))
    assert d_mod.account == "agy-claude"
    assert d_mod.route == "review (after agy-gemini)"

    d_cl_mod = router.preview(RouteRequest(kind="review", tier="standard", after_account="sonnet-medium"))
    assert d_cl_mod.account == "agy-gemini"
    assert d_cl_mod.route == "review (after claude-sub)"

    # Unknown label value falls back to default review route
    d_unk = router.preview(RouteRequest(kind="review", tier="standard", after_account="no-such-model"))
    assert d_unk.account == "claude-sub"
    assert d_unk.route == "review"


def test_pr_land_routes_review_from_impl_model_label_and_across_resume(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "pr-land-test",
            "entry": "pr-land",
            "modules": {
                "fetch-pr": {"type": "exec", "cmd": "true"},
                "review": {
                    "type": "agent",
                    "requires": "llm(review:standard)",
                    "access": "read-only",
                    "session": "fresh",
                    "prompt": "review {{task.id}}",
                    "outputs": ["review.findings"],
                },
                "security-review": {
                    "type": "agent",
                    "requires": "llm(review:standard)",
                    "access": "read-only",
                    "session": "fresh",
                    "prompt": "sec review {{task.id}}",
                    "outputs": ["security.findings"],
                },
            },
            "flows": {
                "pr-land": [
                    {"use": "fetch-pr"},
                    {"use": "review"},
                    {"use": "security-review"},
                ]
            },
        }
    )
    spec = _policy(
        {
            "accounts": ["claude-sub"],
            "prefer": "order",
            "after": {"agy-gemini": ["agy-claude"]},
        }
    )
    task = Task(id="TASK-PR1", title="PR", tier="standard", labels=["pr:42", "impl-model:gemini-4-neon-medium"])
    tasks = FakeTaskProvider([task])

    # Plan previews pr-land/review on agy-claude via the task's impl-model label
    report = build_plan(wf, router=_router(spec), task=task, check_tasks=[task])
    by_step = {f"{s.flow}/{s.step_id}": s for s in report.steps}
    assert by_step["pr-land/review"].account == "agy-claude"
    assert by_step["pr-land/review"].route == "review (after agy-gemini)"

    # Engine: first run cancels during review; resume still routes review and security-review to agy-claude
    runs_dir = tmp_path / "runs"
    ws_prov = FakeWorkspaceProvider(tmp_path / "lanes", shared=False)

    async def _cancel_review(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        raise asyncio.CancelledError

    engine1 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=_router(spec),
        tasks=tasks,
        workspace=ws_prov,
        harness_factory=lambda name: FakeHarness(name, handler=_cancel_review),
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(engine1.run(only_task="TASK-PR1"))

    run_id = next(runs_dir.iterdir()).name

    async def _pass_all(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if "sec review" in req.prompt:
            return SessionResult(ok=True, session_id="sec-1", text='```json\n{"security.findings": []}\n```')
        return SessionResult(ok=True, session_id="rev-1", text='```json\n{"review.findings": []}\n```')

    engine2 = StepEngine(
        wf,
        runs_dir=runs_dir,
        router=_router(spec),
        tasks=tasks,
        workspace=ws_prov,
        harness_factory=lambda name: FakeHarness(name, handler=_pass_all),
    )
    res2 = asyncio.run(engine2.run(only_task="TASK-PR1", run_id=run_id))
    assert res2.ok, res2.error

    journal = EventJournal(runs_dir / run_id)
    started = [(ev.node_id, ev.account, ev.route) for ev in journal.read_events() if isinstance(ev, NodeStartedEvent)]
    assert started[-2:] == [
        ("pr-land/review", "agy-claude", "review (after agy-gemini)"),
        ("pr-land/security-review", "agy-claude", "review (after agy-gemini)"),
    ]


def _switch_workflow(build_requires: str, other_requires: str) -> WorkflowSpec:
    """A review that follows a switch, in the entry flow and again in the land flow."""
    classify = {
        "type": "exec",
        "cmd": """echo '{"classify.mode": "a"}'""",
        "outputs": [{"name": "classify.mode", "enum": ["a", "b"]}],
    }
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "main",
            "scheduler": {"land": "land"},
            "modules": {
                "classify": classify,
                "impl-a": {"type": "agent", "requires": build_requires, "prompt": "a"},
                "impl-b": {"type": "agent", "requires": other_requires, "prompt": "b"},
                "review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "check"},
            },
            "flows": {
                "main": [
                    {"use": "classify"},
                    {"id": "route", "type": "switch", "by": "classify.mode", "cases": {"a": "a", "b": "b"}},
                    {"use": "review"},
                ],
                "a": [{"use": "impl-a"}],
                "b": [{"use": "impl-b"}],
                "land": [{"id": "land-review", "use": "review"}],
            },
        }
    )


def _two_implementer_policy(accounts: dict[str, Any] | None = None) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": accounts or _accounts(),
            "routes": {
                "task": ["agy-gemini"],
                "fix": ["claude-sub"],
                "review": {"accounts": ["claude-sub"], "prefer": "order", "after": {"agy-gemini": ["agy-claude"]}},
            },
        }
    )


def test_plan_after_a_switch_follows_the_case_the_run_takes(tmp_path: Path) -> None:
    wf = _switch_workflow("llm(task:standard)", "llm(task:standard)")
    spec = _two_implementer_policy()
    task = Task(id="TASK-1", title="T", tier="standard")
    by_step = {s.step_id: s for s in build_plan(wf, router=_router(spec), task=task).steps}
    for step in ("review", "land-review"):
        assert (by_step[step].account, by_step[step].route) == ("agy-claude", "review (after agy-gemini)")
        assert by_step[step].route_alternatives == []

    async def _ok(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="s", text="done")

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=_router(spec),
        tasks=FakeTaskProvider([task]),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, handler=_ok),
    )
    res = asyncio.run(engine.run(only_task="TASK-1"))
    assert res.ok, res.error
    started = {
        ev.step_id: (ev.account, ev.route)
        for ev in EventJournal(tmp_path / "runs" / res.run_id).read_events()
        if isinstance(ev, NodeStartedEvent)
    }
    for step in ("review", "land-review"):
        assert started[step] == (by_step[step].account, by_step[step].route)


def test_plan_names_every_route_when_switch_cases_lead_to_different_ones(tmp_path: Path) -> None:
    wf = _switch_workflow("llm(task:standard)", "llm(fix:standard)")
    by_step = {s.step_id: s for s in build_plan(wf, router=_router(_two_implementer_policy())).steps}
    review = by_step["review"]
    assert (review.account, review.harness, review.route) == (None, None, None)
    assert review.route_alternatives == ["agy-claude by review (after agy-gemini)", "claude-sub by review"]

    wf_path, pol_path = tmp_path / "wf.yaml", tmp_path / "policy.yaml"
    wf_path.write_text(yaml.safe_dump(wf.model_dump(mode="json", by_alias=True, exclude_defaults=True)), encoding="utf-8")
    pol_path.write_text(
        yaml.safe_dump(_two_implementer_policy().model_dump(mode="json", by_alias=True, exclude_defaults=True)),
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["plan", str(wf_path), "--policy", str(pol_path)], env={"COLUMNS": "600"})
    assert res.exit_code == 0, res.output
    assert "depends on the path: agy-claude by review (after agy-gemini) or claude-sub by review" in res.output


def test_plan_reports_a_route_refused_after_only_one_switch_case() -> None:
    accounts = _accounts()
    accounts["agy-claude"]["opt_in"] = True
    task = Task(id="TASK-1", title="T", tier="standard")
    wf = _switch_workflow("llm(fix:standard)", "llm(task:standard)")
    report = build_plan(wf, router=_router(_two_implementer_policy(accounts)), task=task)
    assert any("main/review" in p and "review (after agy-gemini)" in p for p in report.problems), report.problems


def test_plan_routes_a_land_flow_after_the_unit_flow_of_a_pool() -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "wave",
            "scheduler": {"land": "land"},
            "modules": {
                "implement": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do"},
                "review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "check"},
            },
            "flows": {
                "wave": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "implement"}],
                "land": [{"use": "review"}],
            },
        }
    )
    by_step = {f"{s.flow}/{s.step_id}": s for s in build_plan(wf, router=_router(_two_implementer_policy())).steps}
    # the wave lands with no agent node before it, each unit lands after its implementer
    assert by_step["land/review"].route_alternatives == [
        "claude-sub by review",
        "agy-claude by review (after agy-gemini)",
    ]


@pytest.mark.parametrize(
    ("label", "warning"),
    [
        ("impl-model:gemini-4-neon", "names no account and no model"),
        ("impl-model:sonnet-medium", "several accounts (claude-sub, claude-api); 'claude-sub' applies"),
        ("impl-model:agy-gemini", None),
    ],
)
def test_run_logs_an_impl_model_label_that_names_no_single_account(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, label: str, warning: str | None
) -> None:
    accounts = _accounts()
    accounts["claude-api"] = {**accounts["claude-sub"]}
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "main",
            "modules": {"review": {"type": "agent", "requires": "llm(review:standard)", "prompt": "check"}},
            "flows": {"main": [{"use": "review"}]},
        }
    )

    async def _ok(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="s", text="done")

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=_router(_two_implementer_policy(accounts)),
        tasks=FakeTaskProvider([Task(id="TASK-1", title="T", tier="standard", labels=[label])]),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, handler=_ok),
    )
    with caplog.at_level("WARNING"):
        res = asyncio.run(engine.run(only_task="TASK-1"))
    assert res.ok, res.error
    logged = [r.getMessage() for r in caplog.records if "impl-model:" in r.getMessage()]
    assert len(logged) == (1 if warning else 0)
    if warning:
        assert warning in logged[0]
