"""`dop resume` after `on_fail: {park: true}` goes on from the route and session the parked attempt
left, as a rerun that did not park does."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from test_limit_retry import Clock
from test_prompt_artifacts import _ok_exec
from test_resume_prompt import _Run, _started, _two_accounts, _wf

from dopflow.engine import ExecResult, StepEngine
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec


def _wf_park(session: str = "resume", *, edge: str | None = None) -> WorkflowSpec:
    """`impl` with a parking `on_fail`; with `edge`, `rev` sends the walk back to it under that `session`."""
    raw = _wf(session=edge or "resume").model_dump(by_alias=True, exclude_unset=True)
    raw["modules"]["impl"]["session"] = session
    raw["modules"]["fix"] = {"type": "exec", "cmd": "repair"}
    impl: dict[str, Any] = {"use": "impl", "on_fail": {"call": "fix", "max": 2, "park": True}}
    raw["flows"]["build"] = [impl, *(raw["flows"]["build"][1:] if edge else [])]
    return WorkflowSpec.model_validate(raw)


async def _failing_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
    return ExecResult(1)


def _parking_engine(r: _Run, router: PolicyRouter | None = None) -> StepEngine:
    engine = r.engine(router)
    engine.exec_runner = _failing_exec
    engine.tasks.capabilities = frozenset()  # type: ignore[union-attr, misc]  # a park asks whether to comment
    return engine


class _Parking(_Run):
    """Fails the agent sessions numbered in `failing` (1 is the first of `impl`), and every repair."""

    def __init__(self, *args: Any, failing: set[int], **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.failing = failing

    def impl(self) -> list[SessionRequest]:
        return [q for q in self.requests if not q.prompt.startswith("REVIEW")]

    async def handler(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        res = await super().handler(req, on_event)
        if not req.prompt.startswith("REVIEW") and len(self.impl()) in self.failing:
            return SessionResult(ok=False, session_id=res.session_id, error="boom")
        return res

    def park_and_resume(self, router: PolicyRouter | None = None, **kw: Any) -> None:
        for parks in (True, False):
            engine = _parking_engine(self, router)
            for name, value in kw.items():
                setattr(engine, name, value)
            outcome = asyncio.run(engine.run(only_task="TASK-41"))
            assert outcome.ok is not parks, outcome.error


@pytest.mark.parametrize("session", ["resume", "fresh"])
def test_resume_after_a_park_goes_on_as_the_module_session_says(tmp_path: Path, session: str) -> None:
    r = _Parking(tmp_path, _wf_park(session), [], failing={1})
    r.park_and_resume()
    second = r.impl()[1]
    resumed = session == "resume"
    assert second.resume_session_id == ("impl-1" if resumed else None)
    assert second.prompt.startswith("FOLLOW") is resumed


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_resume_after_a_park_keeps_the_account_the_parked_attempt_moved_to(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    router = _two_accounts(clock)
    r = _Parking(tmp_path, _wf_park(edge="resume"), ["first round", ""], failing={2}, sleep_fn=clock.sleep)
    original = r.handler

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.prompt.startswith("REVIEW") and len(r.impl()) == 1:  # acct-a is blocked from here on
            router.report_limit("acct-a", resets_at=int(clock.now) + 3600)
        return await original(req, on_event)

    r.handler = handler  # type: ignore[method-assign]
    r.park_and_resume(router, on_harness_switch=mode)
    impl = r.impl()
    assert impl[1].resume_session_id is None  # the move to acct-b starts a session of its own
    session_b = f"impl-{r.requests.index(impl[1]) + 1}"
    assert impl[2].resume_session_id == session_b
    assert impl[2].prompt.startswith("FOLLOW")


def test_resume_after_a_park_does_not_apply_the_edge_session_the_parked_attempt_took(tmp_path: Path) -> None:
    r = _Parking(tmp_path, _wf_park(edge="fresh"), ["first round", ""], failing={2})
    r.park_and_resume()
    impl = r.impl()
    assert impl[1].resume_session_id is None
    assert impl[2].resume_session_id == f"impl-{r.requests.index(impl[1]) + 1}"


def test_resume_after_a_park_continues_the_session_of_the_repair_agent(tmp_path: Path) -> None:
    raw = _wf_park().model_dump(by_alias=True, exclude_unset=True)
    raw["modules"]["check"] = {"type": "exec", "cmd": "check"}
    raw["flows"]["build"] = [{"use": "check", "on_fail": {"call": "impl", "max": 2, "park": True}}]
    r = _Parking(tmp_path, WorkflowSpec.model_validate(raw), [], failing={1})
    for _ in range(2):
        engine = _parking_engine(r)
        asyncio.run(engine.run(only_task="TASK-41"))
    second = r.impl()[1]
    assert second.resume_session_id == "impl-1"
    assert second.prompt.startswith("FOLLOW")


def _wf_repair_goto(module: str, edge: str) -> WorkflowSpec:
    """`gate` parks over `repair`, where a failing `check` jumps to the agent `fix` under `session: <edge>`."""
    return WorkflowSpec.model_validate(
        {
            "name": "repair-goto",
            "modules": {
                "gate": {"type": "exec", "cmd": "gate"},
                "check": {"type": "exec", "cmd": "check"},
                "fix": {"type": "agent", "requires": "llm(task:standard)", "prompt": "FIX", "session": module},
                "verify": {"type": "exec", "cmd": "verify"},
            },
            "flows": {
                "build": [{"use": "gate", "on_fail": {"call": "repair", "max": 3, "park": True}}],
                "repair": [
                    {"use": "check", "on_fail": {"goto": "fix", "session": edge, "max": 3}},
                    {"use": "fix"},
                    {"use": "verify"},
                ],
            },
        }
    )


@pytest.mark.parametrize(("module", "edge", "resumed"), [("resume", "fresh", None), ("fresh", "resume", "impl-1")])
def test_an_edge_session_in_the_called_flow_wins_after_a_park(
    tmp_path: Path, module: str, edge: str, resumed: str | None
) -> None:
    r = _Run(tmp_path, _wf_repair_goto(module, edge), [])
    runs: dict[str, int] = {}

    async def commands(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        runs[cmd] = runs.get(cmd, 0) + 1
        fails = cmd == "check" or (cmd == "gate" and runs[cmd] <= 2) or (cmd == "verify" and runs[cmd] == 1)
        return ExecResult(1 if fails else 0)

    for parks in (True, False):
        engine = _parking_engine(r)
        engine.exec_runner = commands
        outcome = asyncio.run(engine.run(only_task="TASK-41"))
        assert outcome.ok is not parks, outcome.error
    assert [q.resume_session_id for q in r.requests] == [None, resumed]


def test_resume_after_a_park_knows_the_accounts_of_the_repair_agents_in_start_order(tmp_path: Path) -> None:
    accounts = {
        name: {"harness": "claude", "models": {"task": "opus", "repair": "opus", "mend": "opus", "review": "opus"}}
        for name in ("a", "b", "c")
    }
    router = PolicyRouter(
        PolicySpec.model_validate(
            {
                "accounts": accounts,
                "routes": {
                    "task:standard": ["a"],
                    "repair": ["b"],
                    "mend": ["c"],
                    "review": {"accounts": ["a", "b", "c"], "after": {"a": ["b"], "b": ["c"], "c": ["a"]}},
                },
            }
        )
    )
    agent: dict[str, Any] = {"type": "agent", "prompt": "GO"}
    wf = WorkflowSpec.model_validate(
        {
            "name": "repair-account",
            "modules": {
                "impl": {**agent, "requires": "llm(task:standard)"},
                "gate": {"type": "exec", "cmd": "gate"},
                "fix": {**agent, "requires": "llm(repair)"},
                "mend": {**agent, "requires": "llm(mend)"},
                "check": {"type": "exec", "cmd": "check"},
                "review": {**agent, "requires": "llm(review)"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "gate", "on_fail": {"call": "repair", "max": 2, "park": True}},
                    {"use": "review"},
                ],
                "repair": [{"use": "fix"}, {"use": "mend"}, {"use": "check"}],
            },
        }
    )
    r = _Run(tmp_path, wf, [])
    outcome = asyncio.run(_parking_engine(r, router).run(only_task="TASK-41"))
    assert not outcome.ok
    engine = _parking_engine(r, router)
    engine.exec_runner = _ok_exec
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    assert [s.account for s in _started(outcome) if s.node_type == "agent"] == ["a", "b", "c", "a"]


def test_resume_after_a_park_reads_a_repair_agents_kind_from_the_outputs_of_the_parked_repair(tmp_path: Path) -> None:
    accounts = {name: {"harness": "claude", "models": {"task": "opus", "repair": "opus"}} for name in ("a", "b", "c")}
    router = PolicyRouter(
        PolicySpec.model_validate(
            {
                "accounts": accounts,
                "routes": {
                    "task:standard": ["a"],
                    "repair": {"accounts": ["a", "b", "c"], "after": {"a": ["b"], "b": ["c"]}},
                },
            }
        )
    )
    agent: dict[str, Any] = {"type": "agent", "prompt": "GO"}
    wf = WorkflowSpec.model_validate(
        {
            "name": "repair-kind",
            "modules": {
                "impl": {**agent, "requires": "llm(task:standard)"},
                "gate": {"type": "exec", "cmd": "gate"},
                "triage": {"type": "exec", "cmd": "triage", "outputs": ["triage.kind"]},
                "fix": {**agent, "requires": "llm({{triage.kind}})"},
                "check": {"type": "exec", "cmd": "check"},
            },
            "flows": {
                "build": [{"use": "impl"}, {"use": "gate", "on_fail": {"call": "repair", "max": 3, "park": True}}],
                "repair": [{"use": "triage"}, {"use": "fix"}, {"use": "check"}],
            },
        }
    )
    r = _Run(tmp_path, wf, [])
    for parks, failing in ((True, {"gate": 1, "check": 1}), (False, {"gate": 1})):
        left = dict(failing)

        async def commands(cmd: str, cwd: Path, env: dict[str, str], left: dict[str, int] = left) -> ExecResult:
            if cmd == "triage":
                return ExecResult(0, '```json\n{"triage.kind": "repair"}\n```')
            left[cmd] = left.get(cmd, 0) - 1
            return ExecResult(int(left[cmd] >= 0))

        engine = _parking_engine(r, router)
        engine.exec_runner = commands
        outcome = asyncio.run(engine.run(only_task="TASK-41"))
        assert outcome.ok is not parks, outcome.error
    assert [s.account for s in _started(outcome) if s.step_id == "fix"] == ["b", "b"]


_TWO_PARKS: dict[str, Any] = {
    "repair": [{"use": "fix"}, {"use": "check"}, {"use": "verify"}],
}
_NESTED_PARKS: dict[str, Any] = {
    "repair": [{"use": "inner", "on_fail": {"call": "deepen", "max": 3, "park": True}}, {"use": "fix"}, {"use": "verify"}],
    "deepen": [{"use": "check"}, {"use": "probe"}],
}


@pytest.mark.parametrize(
    ("flows", "failing"),
    [
        pytest.param(_TWO_PARKS, [{"gate": 1, "verify": 1}, {"gate": 1, "verify": 1}, {"gate": 1}], id="two-parks"),
        pytest.param(
            _NESTED_PARKS, [{"gate": 1, "inner": 1, "probe": 1}, {"verify": 1}, {"gate": 1}], id="nested-parks"
        ),
    ],
)
def test_resume_reads_a_parked_agents_kind_from_the_outputs_its_own_run_saw(
    tmp_path: Path, flows: dict[str, Any], failing: list[dict[str, int]]
) -> None:
    """`plan` makes `fix` a `repair` agent; `check` delivers `hard`, which only its own run goes on with."""
    accounts = {name: {"harness": "claude", "models": {"task": "o", "repair": "o", "hard": "o"}} for name in "abc"}
    repair = {"accounts": ["a", "b", "c"], "after": {"a": ["b"], "b": ["c"]}}
    router = PolicyRouter(
        PolicySpec.model_validate(
            {"accounts": accounts, "routes": {"task:standard": ["a"], "hard": ["b"], "repair": repair}}
        )
    )
    agent: dict[str, Any] = {"type": "agent", "prompt": "GO"}
    execs = {name: {"type": "exec", "cmd": name} for name in ("gate", "inner", "probe", "verify")}
    wf = WorkflowSpec.model_validate(
        {
            "name": "parked-kinds",
            "modules": {
                **execs,
                "plan": {"type": "exec", "cmd": "plan", "outputs": ["next.kind"]},
                "check": {"type": "exec", "cmd": "check", "outputs": ["next.kind"]},
                "impl": {**agent, "requires": "llm(task:standard)"},
                "fix": {**agent, "requires": "llm({{next.kind}})"},
            },
            "flows": {
                "build": [
                    {"use": "plan"},
                    {"use": "impl"},
                    {"use": "gate", "on_fail": {"call": "repair", "max": 4, "park": True}},
                ],
                **flows,
            },
        }
    )
    r = _Run(tmp_path, wf, [])
    kinds = {"plan": "repair", "check": "hard"}
    fixed: list[str | None] = []
    for run, fails in enumerate(failing, 1):
        left = dict(fails)

        async def commands(cmd: str, cwd: Path, env: dict[str, str], left: dict[str, int] = left) -> ExecResult:
            if cmd in kinds:
                return ExecResult(0, f'```json\n{{"next.kind": "{kinds[cmd]}"}}\n```')
            left[cmd] = left.get(cmd, 0) - 1
            return ExecResult(int(left[cmd] >= 0))

        engine = _parking_engine(r, router)
        engine.exec_runner = commands
        outcome = asyncio.run(engine.run(only_task="TASK-41"))
        assert outcome.ok is (run == len(failing)), outcome.error
        fixed = [s.account for s in _started(outcome) if s.step_id == "fix"]
    assert fixed == ["b"] * len(fixed) and len(fixed) > 1


def test_resume_shows_a_called_flows_agents_an_output_delivered_before_an_inner_park(tmp_path: Path) -> None:
    """`check` delivers `hard` before `inner` parks, and `fix`, inside the call of `inner`, is a `hard` agent."""
    accounts = {name: {"harness": "claude", "models": {"task": "o", "repair": "o", "hard": "o"}} for name in "abc"}
    repair = {"accounts": ["a", "b", "c"], "after": {"a": ["b"], "b": ["c"]}}
    router = PolicyRouter(
        PolicySpec.model_validate(
            {"accounts": accounts, "routes": {"task:standard": ["a"], "hard": ["b"], "repair": repair}}
        )
    )
    agent: dict[str, Any] = {"type": "agent", "prompt": "GO"}
    execs = {name: {"type": "exec", "cmd": name} for name in ("gate", "inner", "probe", "verify")}
    wf = WorkflowSpec.model_validate(
        {
            "name": "outputs-before-a-park",
            "modules": {
                **execs,
                "plan": {"type": "exec", "cmd": "plan", "outputs": ["next.kind"]},
                "check": {"type": "exec", "cmd": "check", "outputs": ["next.kind"]},
                "impl": {**agent, "requires": "llm(task:standard)"},
                "fix": {**agent, "requires": "llm({{next.kind}})"},
                "tail": {**agent, "requires": "llm(repair)"},
            },
            "flows": {
                "build": [
                    {"use": "plan"},
                    {"use": "impl"},
                    {"use": "gate", "on_fail": {"call": "repair", "max": 4, "park": True}},
                    {"use": "tail"},
                ],
                "repair": [
                    {"use": "check"},
                    {"use": "inner", "on_fail": {"call": "deepen", "max": 3, "park": True}},
                    {"use": "verify"},
                ],
                "deepen": [{"use": "fix"}, {"use": "probe"}],
            },
        }
    )
    r = _Run(tmp_path, wf, [])
    kinds = {"plan": "repair", "check": "hard"}
    failing = [{"gate": 1, "inner": 1, "probe": 1}, {"verify": 1}, {}]
    for run, fails in enumerate(failing, 1):
        left = dict(fails)

        async def commands(cmd: str, cwd: Path, env: dict[str, str], left: dict[str, int] = left) -> ExecResult:
            if cmd in kinds:
                return ExecResult(0, f'```json\n{{"next.kind": "{kinds[cmd]}"}}\n```')
            left[cmd] = left.get(cmd, 0) - 1
            return ExecResult(int(left[cmd] >= 0))

        engine = _parking_engine(r, router)
        engine.exec_runner = commands
        outcome = asyncio.run(engine.run(only_task="TASK-41"))
        assert outcome.ok is (run == len(failing)), outcome.error
    agents = [(s.step_id, s.account) for s in _started(outcome) if s.node_type == "agent"]
    assert agents == [("impl", "a"), ("fix", "b"), ("tail", "c")]
