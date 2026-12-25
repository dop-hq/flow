"""A module's `resume_prompt` goes to a node that runs again and continues its session with
`session: resume`; every other start sends the full `prompt`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_engine_and_cli import FakeHarness
from test_limit_retry import Clock, _limited
from test_prompt_artifacts import _FakeTasks, _ok_exec, _task

from dopflow.engine import StepEngine
from dopflow.engine.resume_config import diff_run_config, module_fingerprint
from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent, SessionBoundEvent
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider
from dopflow.validation import validate_workflow

FULL = "FULL {{task.id}} round {{attempt.number}}"
FOLLOW = "FOLLOW newest={{rev.findings}} full={{attempt.full_prompt}}"


def _wf(*, resume_prompt: str | None = FOLLOW, session: str = "resume", extra: dict[str, Any] | None = None) -> WorkflowSpec:
    impl: dict[str, Any] = {"type": "agent", "requires": "llm(task:standard)", "prompt": FULL}
    if resume_prompt is not None:
        impl["resume_prompt"] = resume_prompt
    return WorkflowSpec.model_validate(
        {
            "name": "rp",
            "modules": {
                "impl": impl,
                "rev": {
                    "type": "agent",
                    "requires": "llm(review)",
                    "prompt": "REVIEW {{history.rev.findings}}",
                    "outputs": ["rev.findings"],
                },
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "rev", "on_findings": {"goto": "impl", "session": session, "max": 3}},
                ]
            },
            **(extra or {}),
        }
    )


def _findings(label: str) -> str:
    body = json.dumps([{"file": "a.py", "line": 1, "severity": "high", "body": label}]) if label else "[]"
    return f'```json\n{{"rev.findings": {body}}}\n```'


class _Run:
    """One run of `_wf` against a harness that reviews with `rounds` in turn."""

    def __init__(self, tmp_path: Path, wf: WorkflowSpec, rounds: list[str], *, accounts: int = 1, **engine_kw: Any) -> None:
        self.requests: list[SessionRequest] = []
        self.files: list[dict[str, str]] = []
        self.rounds = list(rounds)
        self.tmp_path = tmp_path
        self.wf = wf
        self.accounts = accounts
        self.engine_kw = engine_kw
        self.fail_resume_of: set[int] = set()

    async def handler(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        assert req.artifacts_dir is not None
        self.requests.append(req)
        self.files.append({p.name: p.read_text(encoding="utf-8") for p in req.artifacts_dir.glob("prompt-*.md")})
        if len(self.requests) in self.fail_resume_of and req.resume_session_id:
            return SessionResult(ok=False, resume_failed=True, error="session not found")
        if req.prompt.startswith("REVIEW"):
            return SessionResult(ok=True, session_id=f"rev-{len(self.requests)}", text=_findings(self.rounds.pop(0)))
        return SessionResult(ok=True, session_id=req.resume_session_id or f"impl-{len(self.requests)}", text="done")

    def engine(self, router: PolicyRouter | None = None, **kw: Any) -> StepEngine:
        return StepEngine(
            self.wf,
            runs_dir=self.tmp_path / "runs",
            router=router,
            tasks=_FakeTasks(_task()),
            workspace=FakeWorkspaceProvider(self.tmp_path / "lanes", shared=False),
            harness_factory=lambda name: FakeHarness(name, self.handler),
            exec_runner=_ok_exec,
            **{**self.engine_kw, **kw},
        )

    def run(self, **kw: Any) -> Any:
        outcome = asyncio.run(self.engine(**kw).run(only_task="TASK-41"))
        assert outcome.ok, outcome.error
        return outcome


def _started(outcome: Any) -> list[NodeStartedEvent]:
    return [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]


def test_goto_resume_sends_the_resume_prompt_with_the_newest_round_and_the_full_prompt_path(tmp_path: Path) -> None:
    r = _Run(tmp_path, _wf(), ["first round", "second round", ""])
    outcome = r.run()
    run_dir = outcome.events_path.parent
    impl = [(q, f) for q, f in zip(r.requests, r.files, strict=True) if not q.prompt.startswith("REVIEW")]

    full_path = run_dir / "artifacts" / "prompt-build_impl-1.md"
    assert impl[0][0].prompt == "FULL TASK-41 round 1"
    assert impl[0][0].resume_session_id is None
    # the follow-up reads the newest findings alone and the path of the first, full prompt
    second, third = impl[1][0], impl[2][0]
    assert second.resume_session_id == "impl-1"
    assert second.prompt.startswith("FOLLOW newest=")
    assert "first round" in second.prompt and "second round" not in second.prompt
    assert second.prompt.endswith(f"full={full_path}")
    assert "second round" in third.prompt and "first round" not in third.prompt
    assert third.prompt.endswith(f"full={full_path}")
    # that file exists when the follow-up session starts, and still holds the full prompt
    assert impl[1][1]["prompt-build_impl-1.md"] == "FULL TASK-41 round 1"
    # each prompt file holds what was sent, and the journal tells follow-ups apart
    starts = [s for s in _started(outcome) if s.step_id == "impl"]
    assert [s.prompt_kind for s in starts] == [None, "resume", "resume"]
    assert [(run_dir / (s.prompt_path or "")).read_text(encoding="utf-8") for s in starts] == [
        q.prompt for q, _ in impl
    ]


def test_a_module_without_resume_prompt_resends_prompt(tmp_path: Path) -> None:
    r = _Run(tmp_path, _wf(resume_prompt=None), ["first round", ""])
    r.run()
    impl = [q for q in r.requests if not q.prompt.startswith("REVIEW")]
    assert [q.prompt for q in impl] == ["FULL TASK-41 round 1", "FULL TASK-41 round 2"]
    assert impl[1].resume_session_id == "impl-1"


def test_without_session_resume_the_edge_sends_the_full_prompt(tmp_path: Path) -> None:
    r = _Run(tmp_path, _wf(session="fresh"), ["first round", ""])
    r.run()
    impl = [q for q in r.requests if not q.prompt.startswith("REVIEW")]
    assert [q.prompt for q in impl] == ["FULL TASK-41 round 1", "FULL TASK-41 round 2"]
    assert [q.resume_session_id for q in impl] == [None, None]


def test_the_fresh_retry_after_resume_failed_sends_the_full_prompt(tmp_path: Path) -> None:
    r = _Run(tmp_path, _wf(), ["first round", ""])
    r.fail_resume_of = {3}  # the follow-up: the runner no longer knows the session
    outcome = r.run()
    run_dir = outcome.events_path.parent
    follow, retry = r.requests[2], r.requests[3]
    assert follow.prompt.startswith("FOLLOW") and follow.resume_session_id == "impl-1"
    assert retry.resume_session_id is None
    assert "[dopflow handover: previous session id not found]" in retry.prompt
    assert retry.prompt.endswith("FULL TASK-41 round 2") and "FOLLOW" not in retry.prompt
    # the file on disk holds what the fresh session was sent, beside the follow-up that failed
    assert (run_dir / "artifacts" / "prompt-build_impl-2.md").read_text(encoding="utf-8") == follow.prompt
    assert (run_dir / "artifacts" / "prompt-build_impl-2.r1.md").read_text(encoding="utf-8") == retry.prompt
    assert [s.prompt_kind for s in _started(outcome) if s.step_id == "impl"] == [None, "resume", None]


def _two_accounts(clock: Clock) -> PolicyRouter:
    accounts = {
        "acct-a": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
        "acct-b": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
    }
    policy = PolicySpec.model_validate(
        {
            "accounts": accounts,
            "routes": {"task:standard": ["acct-a", "acct-b"], "review": ["acct-b"]},
            "policy": {"wait_for_reset_up_to_min": 10},
        }
    )
    return PolicyRouter(policy, clock=clock)


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_a_start_on_another_account_sends_the_full_prompt(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    router = _two_accounts(clock)
    r = _Run(tmp_path, _wf(), ["first round", ""], sleep_fn=clock.sleep)
    original = r.handler

    async def blocking(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.prompt.startswith("REVIEW"):  # the implement session's account hits its limit meanwhile
            router.report_limit("acct-a", resets_at=int(clock.now) + 3600)
        return await original(req, on_event)

    r.handler = blocking  # type: ignore[method-assign]
    engine = r.engine(router)
    engine.on_harness_switch = mode  # type: ignore[assignment]
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error

    impl = [q for q in r.requests if not q.prompt.startswith("REVIEW")]
    assert impl[1].resume_session_id is None
    assert "FOLLOW" not in impl[1].prompt and impl[1].prompt.endswith("FULL TASK-41 round 2")
    assert ("[dopflow handover" in impl[1].prompt) == (mode == "takeover")
    assert [s.prompt_kind for s in _started(outcome) if s.step_id == "impl"] == [None, None]


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_a_follow_up_that_hits_an_account_limit_goes_to_the_other_account_in_full(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    router = _two_accounts(clock)
    r = _Run(tmp_path, _wf(), ["first round", ""], sleep_fn=clock.sleep)
    original = r.handler
    limited: list[int] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.prompt.startswith("FOLLOW") and not limited:
            limited.append(1)
            r.requests.append(req)
            return _limited("impl-1", reset_in=3600)
        return await original(req, on_event)

    r.handler = handler  # type: ignore[method-assign]
    engine = r.engine(router)
    engine.on_harness_switch = mode  # type: ignore[assignment]
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    impl = [q for q in r.requests if not q.prompt.startswith("REVIEW")]
    assert impl[1].prompt.startswith("FOLLOW")
    assert impl[2].resume_session_id is None
    assert "FOLLOW" not in impl[2].prompt and impl[2].prompt.endswith("FULL TASK-41 round 2")
    assert [s.prompt_kind for s in _started(outcome) if s.step_id == "impl"] == [None, "resume", None]


def _seed_interrupted(tmp_path: Path, *, kind: str | None) -> tuple[Path, str]:
    run_id = "20261216-1000-aaaa"
    journal = EventJournal(tmp_path / "runs" / run_id)
    journal.append(RunStartedEvent(run_id=run_id, workflow="rp", entry="build", only_task="TASK-41"))
    journal.append(
        NodeStartedEvent(
            node_id="build/impl", flow="build", step_id="impl", module="impl", node_type="agent",
            task_id="TASK-41", attempt=2, account="acct-a", harness="claude", model="opus",
            prompt_path="artifacts/prompt-build_impl-2.md", prompt_kind="resume" if kind else None,  # type: ignore[arg-type]
        )
    )  # fmt: skip
    journal.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-41", session_id="sess-1"))
    return tmp_path / "runs", run_id


@pytest.mark.parametrize("kind", [None, "resume"])
def test_dop_resume_resends_the_prompt_the_interrupted_attempt_had_been_sent(tmp_path: Path, kind: str | None) -> None:
    _seed_interrupted(tmp_path, kind=kind)
    clock = Clock()
    r = _Run(tmp_path, _wf(), ["", ""], sleep_fn=clock.sleep)
    outcome = asyncio.run(r.engine(_two_accounts(clock)).run(only_task="TASK-41", run_id="20261216-1000-aaaa"))
    assert outcome.ok, outcome.error
    first = r.requests[0]
    assert first.resume_session_id == "sess-1"
    assert first.prompt.startswith("FOLLOW") == (kind is not None)
    assert first.prompt.startswith("FULL") == (kind is None)
    assert [s.prompt_kind for s in _started(outcome) if s.step_id == "impl"] == [kind, kind]


def test_the_last_full_prompt_is_per_task_even_when_two_tasks_share_one_prompt_file_name(tmp_path: Path) -> None:
    journal = EventJournal(tmp_path / "run")
    common: dict[str, Any] = {"node_id": "build/impl", "flow": "build", "step_id": "impl", "module": "impl", "node_type": "agent"}
    journal.append(NodeStartedEvent(task_id="T-1", attempt=1, prompt_path="artifacts/prompt-build_impl-1.md", **common))
    journal.append(NodeStartedEvent(task_id="T-2", attempt=1, prompt_path="artifacts/prompt-build_impl-1.r1.md", **common))
    journal.append(
        NodeStartedEvent(task_id="T-1", attempt=2, prompt_path="artifacts/prompt-build_impl-2.md", prompt_kind="resume", **common)
    )
    assert journal.last_full_prompt("build/impl", "T-1") == "artifacts/prompt-build_impl-1.md"
    assert journal.last_full_prompt("build/impl", "T-2") == "artifacts/prompt-build_impl-1.r1.md"
    assert journal.last_full_prompt("build/impl", "T-3") is None
    assert journal.last_full_prompt("build/other", "T-1") is None


def test_the_fingerprint_follows_the_resume_prompt_and_its_file(tmp_path: Path) -> None:
    (tmp_path / "follow.md").write_text("v1", encoding="utf-8")
    mod = _wf(resume_prompt="follow.md").modules["impl"]
    plain = _wf(resume_prompt=None).modules["impl"]
    before = module_fingerprint(mod, tmp_path)
    assert module_fingerprint(mod, tmp_path) == before
    (tmp_path / "follow.md").write_text("v2", encoding="utf-8")
    assert module_fingerprint(mod, tmp_path) != before
    assert module_fingerprint(_wf(resume_prompt="other.md").modules["impl"], tmp_path) != before
    # a module without one keeps the fingerprint it had before the key existed
    assert module_fingerprint(plain, tmp_path) == module_fingerprint(plain.model_copy(), tmp_path)
    assert module_fingerprint(plain, tmp_path) != module_fingerprint(mod, tmp_path)


def test_a_changed_resume_prompt_file_is_a_configuration_change_on_resume(tmp_path: Path) -> None:
    (tmp_path / "follow.md").write_text("v1", encoding="utf-8")
    wf = _wf(resume_prompt="follow.md")
    fp = module_fingerprint(wf.modules["impl"], tmp_path)
    events = [
        RunStartedEvent(run_id="r", workflow="rp", entry="build"),
        NodeStartedEvent(
            node_id="build/impl", flow="build", step_id="impl", module="impl", node_type="agent", fingerprint=fp
        ),
    ]
    assert diff_run_config(events, wf, workflow_dir=tmp_path, runs_dir=tmp_path) == []  # type: ignore[arg-type]
    (tmp_path / "follow.md").write_text("v2", encoding="utf-8")
    changes = diff_run_config(events, wf, workflow_dir=tmp_path, runs_dir=tmp_path)  # type: ignore[arg-type]
    assert [c.item for c in changes] == ["node:build/impl"]


def test_validate_checks_the_resume_prompt_like_the_prompt(tmp_path: Path) -> None:
    (tmp_path / "follow.md").write_text("Judge {{rev.findings}} and {{nope.thing}}", encoding="utf-8")
    report = validate_workflow(_wf(resume_prompt="follow.md"), tmp_path)
    assert [w for w in report.warnings if "its resume_prompt" in w and "{{nope.thing}}" in w]
    inline = validate_workflow(_wf(resume_prompt="Judge {{bogus}}"), tmp_path)
    assert [w for w in inline.warnings if "its resume_prompt" in w and "{{bogus}}" in w]
    clean = validate_workflow(_wf(), tmp_path)
    assert not [w for w in clean.warnings if "resume_prompt" in w]


def test_a_resume_prompt_reads_an_output_so_the_output_counts_as_read(tmp_path: Path) -> None:
    wf = _wf(resume_prompt="Judge {{rev.notes}}")
    wf.modules["rev"].outputs.append("rev.notes")
    report = validate_workflow(wf, tmp_path)
    assert not [w for w in report.warnings if "rev.notes" in w]


def test_only_an_agent_module_takes_a_resume_prompt() -> None:
    with pytest.raises(ValueError, match="only an agent module may set resume_prompt"):
        WorkflowSpec.model_validate(
            {"name": "x", "modules": {"c": {"type": "exec", "cmd": "true", "resume_prompt": "p"}}, "flows": {"b": [{"use": "c"}]}}
        )
