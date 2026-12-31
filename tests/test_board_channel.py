"""Agent board channel (`dop board`) through the engine's local Unix-socket broker."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sys
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner
from waits import BOUND_S

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.journal import (
    BoardWriteEvent,
    EventJournal,
    NodeStartedEvent,
    RunStartedEvent,
    format_event,
)
from dopflow.protocols import (
    CanonicalStatus,
    CreatedTask,
    SessionRequest,
    SessionResult,
    Task,
    TaskSpec,
)
from dopflow.scheduler import Scheduler
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]


def _single_agent_workflow(name: str = "board-test", *, concurrency: int | None = None) -> WorkflowSpec:
    data: dict[str, Any] = {
        "version": 1,
        "name": name,
        "entry": "build",
        "modules": {
            "work": {"type": "agent", "access": "worktree-write", "prompt": "do work"},
        },
        "flows": {"build": [{"use": "work"}]},
    }
    if concurrency is not None:
        data["scheduler"] = {"concurrency": concurrency}
    return WorkflowSpec.model_validate(data)


def _dop_board(sock: str | Path | None, *args: str, stdin: str | None = None) -> Any:
    env = {"DOP_SOCKET": str(sock) if sock is not None else None}
    return CliRunner(env=env).invoke(app, ["board", *args], input=stdin)


# ------------------------------------------------------------------ AC #1: create/comment/note/label & journal


def test_dop_board_create_returns_real_task_id_and_journals_write(tmp_path: Path) -> None:
    board = FakeTaskProvider([{"id": "TASK-1", "title": "Root task", "status": "ready"}])
    seen: dict[str, Any] = {}

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            seen["socket"] = req.env.get("DOP_SOCKET")
            res = _dop_board(
                req.env.get("DOP_SOCKET"),
                "create",
                "--title",
                "Follow-up migration",
                "--description",
                "Split schema step",
                "--status",
                "todo",
                "--label",
                "followup",
                "--label",
                "db",
                "--ac",
                "Migration applies cleanly",
                "--depends-on",
                "TASK-1",
                "--parent",
                "TASK-1",
                "--tier",
                "standard",
            )
            seen["exit_code"] = res.exit_code
            seen["stdout"] = res.stdout.strip()
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        _single_agent_workflow(),
        runs_dir=tmp_path / "runs",
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert seen["socket"] is not None
    assert not Path(seen["socket"]).exists()  # socket cleaned up after session ends
    assert seen["exit_code"] == 0
    assert seen["stdout"] == "TASK-2"

    created = board.get_task("TASK-2")
    assert created.title == "Follow-up migration"
    assert created.description == "Split schema step"
    assert created.status == "todo"
    assert created.labels == ["followup", "db"]
    assert [c.text for c in created.criteria] == ["Migration applies cleanly"]
    assert created.dependencies == ["TASK-1"]
    assert created.parent_id == "TASK-1"
    assert created.tier == "standard"

    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    writes = [ev for ev in events if isinstance(ev, BoardWriteEvent)]
    assert len(writes) == 1
    w = writes[0]
    assert w.op == "create"
    assert w.node_id == "build/work"
    assert w.task_id == "TASK-1"
    assert w.attempt == 1
    assert w.target_task_id == "TASK-2"
    assert w.ok is True
    assert w.result["id"] == "TASK-2"
    assert "create TASK-2" in format_event(w)


def test_dop_board_comment_note_and_label_apply_live_and_journal(tmp_path: Path) -> None:
    board = FakeTaskProvider(
        [
            {"id": "TASK-1", "title": "Primary", "status": "ready", "labels": ["old"]},
            {"id": "TASK-9", "title": "Other", "status": "todo"},
        ]
    )
    results: list[tuple[str, int, str]] = []

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = req.env["DOP_SOCKET"]
            for name, args, stdin in (
                ("comment", ["comment", "Live comment from session"], None),
                ("comment-stdin", ["comment", "--task", "TASK-9", "-"], "Multi-line\ncomment"),
                ("note", ["note", "Live note from session"], None),
                ("label", ["label", "--add", "blocked", "--add", "urgent", "--remove", "old"], None),
                ("create-spec", ["create", "--spec", "-", "--json"], json.dumps({"title": "From JSON", "status": "ready"})),
            ):
                res = _dop_board(sock, *args, stdin=stdin)
                results.append((name, res.exit_code, res.stdout.strip()))
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        _single_agent_workflow(),
        runs_dir=tmp_path / "runs",
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert all(code == 0 for _, code, _ in results), results

    # Verify live effects on the board
    assert ("TASK-1", "Live comment from session") in board.comments
    assert ("TASK-9", "Multi-line\ncomment") in board.comments
    assert any(n.endswith("node build/work] Live note from session") for n in board.get_task("TASK-1").meta["notes"])
    assert board.get_task("TASK-1").labels == ["blocked", "urgent"]
    created_json = json.loads(results[-1][2])
    assert created_json["id"] == "TASK-10"
    assert board.get_task("TASK-10").title == "From JSON"
    assert board.get_task("TASK-10").status == "ready"

    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    writes = [ev for ev in events if isinstance(ev, BoardWriteEvent)]
    assert [(w.op, w.target_task_id, w.ok) for w in writes] == [
        ("comment", "TASK-1", True),
        ("comment", "TASK-9", True),
        ("note", "TASK-1", True),
        ("label", "TASK-1", True),
        ("create", "TASK-10", True),
    ]


def test_dop_board_validation_and_provider_errors_fail_cleanly(tmp_path: Path) -> None:
    board = FakeTaskProvider([{"id": "TASK-1", "title": "Root", "status": "ready"}], capabilities={"can_sync"})
    outcomes: dict[str, tuple[int, str]] = {}

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = req.env["DOP_SOCKET"]
            for label, args in (
                ("no_can_create", ["create", "--title", "Blocked create"]),
                ("bad_status", ["create", "--title", "Bad", "--status", "done"]),
                ("blank_title", ["create", "--title", "   "]),
                ("blank_comment", ["comment", "   "]),
                ("empty_label", ["label"]),
                ("unknown_task", ["comment", "--task", "TASK-404", "hello"]),
            ):
                res = _dop_board(sock, *args)
                outcomes[label] = (res.exit_code, res.output)
            # Also verify server-side validation rejects raw invalid JSON over the socket directly
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(sock)
                conn.sendall(b'{"op":"create","spec":{"title":"x","dependencies":[0]}}\n')
                reply = json.loads(conn.makefile("r", encoding="utf-8").readline())
                outcomes["raw_int_dep"] = (0 if reply["ok"] else 1, reply.get("error") or "")
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        _single_agent_workflow(),
        runs_dir=tmp_path / "runs",
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    for key, (code, msg) in outcomes.items():
        assert code != 0, f"{key} should have failed: {msg}"
    assert "can_create" in outcomes["no_can_create"][1]
    assert "TASK-404" in outcomes["unknown_task"][1]
    assert "dependencies" in outcomes["raw_int_dep"][1].lower() or "draft" in outcomes["raw_int_dep"][1].lower()


def test_dop_board_without_running_engine_fails_with_clear_message(tmp_path: Path) -> None:
    # Unset DOP_SOCKET
    for cmd in (["create", "--title", "x"], ["comment", "hi"], ["note", "hi"], ["label", "--add", "a"]):
        res = _dop_board(None, *cmd)
        assert res.exit_code != 0
        assert "DOP_SOCKET" in res.output

    # Stale / missing socket path
    stale = tmp_path / "gone.sock"
    res = _dop_board(stale, "create", "--title", "x")
    assert res.exit_code != 0
    assert str(stale) in res.output or "broker" in res.output.lower()


# ------------------------------------------------------------------ AC #2: parallel lanes & resume idempotency


class _SerialCheckingProvider(FakeTaskProvider):
    """Detects any concurrent/overlapping board write by holding each write open briefly."""

    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        super().__init__(tasks)
        self._probe_lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0
        self.overlapping_detected = False

    def _enter(self) -> None:
        with self._probe_lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            if self.in_flight > 1:
                self.overlapping_detected = True

    def _leave(self) -> None:
        with self._probe_lock:
            self.in_flight -= 1

    def create_task(self, spec: TaskSpec) -> CreatedTask:
        self._enter()
        try:
            time.sleep(0.03)
            return super().create_task(spec)
        finally:
            self._leave()

    def add_comment(self, task_id: str, body: str) -> None:
        self._enter()
        try:
            time.sleep(0.02)
            super().add_comment(task_id, body)
        finally:
            self._leave()

    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        self._enter()
        try:
            time.sleep(0.02)
            super().set_status(task_id, status, note=note, owner=owner)
        finally:
            self._leave()

    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
        self._enter()
        try:
            time.sleep(0.02)
            super().edit_labels(task_id, add, remove)
        finally:
            self._leave()


def test_two_parallel_lanes_writing_at_once_produce_no_lost_or_interleaved_writes(tmp_path: Path) -> None:
    board = _SerialCheckingProvider(
        [
            {"id": "TASK-1", "title": "Lane one", "status": "ready"},
            {"id": "TASK-2", "title": "Lane two", "status": "ready"},
        ]
    )
    both_ready = asyncio.Event()
    arrived = 0
    created_ids: dict[str, list[str]] = {}

    class ParallelHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            nonlocal arrived
            tid = req.env["DOP_TASK_ID"]
            sock = req.env["DOP_SOCKET"]
            arrived += 1
            if arrived == 2:
                both_ready.set()
            await asyncio.wait_for(both_ready.wait(), timeout=BOUND_S)

            # Spawn real subprocesses using `python -m dopflow board ...` so both OS processes
            # hammer the broker concurrently across both lanes.
            env = {**os.environ, "DOP_SOCKET": sock}
            ids: list[str] = []
            for i in range(3):
                p_create = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "dopflow", "board", "create", "--title", f"{tid}-child-{i}",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
                )
                p_comment = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "dopflow", "board", "comment", f"{tid}-comment-{i}",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
                )
                p_label = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "dopflow", "board", "label", "--add", f"tag-{tid}-{i}",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
                )
                (out_c, err_c), (_, err_m), (_, err_l) = await asyncio.gather(
                    p_create.communicate(), p_comment.communicate(), p_label.communicate()
                )
                assert p_create.returncode == 0, err_c.decode()
                assert p_comment.returncode == 0, err_m.decode()
                assert p_label.returncode == 0, err_l.decode()
                ids.append(out_c.decode().strip())
            created_ids[tid] = ids
            return SessionResult(ok=True, session_id=f"s-{tid}", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    wf = _single_agent_workflow(concurrency=2)
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: ParallelHarness(),
    )
    sched = Scheduler(engine, tasks=board, concurrency=2)
    outcome = asyncio.run(sched.run())
    assert outcome.ok, outcome
    assert not board.overlapping_detected
    assert board.max_in_flight == 1

    # All 6 created tasks have distinct real IDs and exist on the board
    all_new_ids = created_ids["TASK-1"] + created_ids["TASK-2"]
    assert len(all_new_ids) == 6
    assert len(set(all_new_ids)) == 6
    for new_id in all_new_ids:
        assert board.get_task(new_id).id == new_id

    # All comments and labels from both lanes landed without loss
    for tid in ("TASK-1", "TASK-2"):
        for i in range(3):
            assert (tid, f"{tid}-comment-{i}") in board.comments
            assert f"tag-{tid}-{i}" in board.get_task(tid).labels


class _Crash(BaseException):
    """Simulates a process crash mid-session."""


def test_resumed_session_does_not_repeat_journaled_board_writes(tmp_path: Path) -> None:
    board = FakeTaskProvider([{"id": "TASK-1", "title": "Resumable", "status": "ready"}])
    first_created_id: list[str] = []
    resumed_created_id: list[str] = []

    class CrashingHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = req.env["DOP_SOCKET"]
            r1 = _dop_board(sock, "create", "--title", "Follow-up task", "--status", "todo")
            assert r1.exit_code == 0, r1.output
            first_created_id.append(r1.stdout.strip())
            r2 = _dop_board(sock, "comment", "First comment")
            assert r2.exit_code == 0, r2.output
            r3 = _dop_board(sock, "note", "First note")
            assert r3.exit_code == 0, r3.output
            r4 = _dop_board(sock, "label", "--add", "wip")
            assert r4.exit_code == 0, r4.output
            raise _Crash("interrupted mid-session")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    wf = _single_agent_workflow()
    runs_dir = tmp_path / "runs"
    engine1 = StepEngine(
        wf,
        runs_dir=runs_dir,
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: CrashingHarness(),
    )
    with pytest.raises(_Crash):
        asyncio.run(engine1.run(only_task="TASK-1"))

    assert first_created_id == ["TASK-2"]
    assert len(board.created) == 1
    assert board.comments == [("TASK-1", "First comment")]
    assert board.label_edits == [("TASK-1", ["wip"], [])]
    notes_before = list(board.get_task("TASK-1").meta.get("notes", []))
    assert sum(n.endswith("] First note") for n in notes_before) == 1

    # Now resume with a fresh StepEngine: the resumed session repeats all four writes and adds one new write.
    class ResumingHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = req.env["DOP_SOCKET"]
            r1 = _dop_board(sock, "create", "--title", "Follow-up task", "--status", "todo", "--json")
            assert r1.exit_code == 0, r1.output
            payload = json.loads(r1.stdout)
            assert payload["replayed"] is True
            resumed_created_id.append(payload["id"])

            assert _dop_board(sock, "comment", "First comment").exit_code == 0
            assert _dop_board(sock, "note", "First note").exit_code == 0
            assert _dop_board(sock, "label", "--add", "wip").exit_code == 0

            # One brand-new write after resume MUST still execute live
            r5 = _dop_board(sock, "create", "--title", "Second follow-up")
            assert r5.exit_code == 0, r5.output
            resumed_created_id.append(r5.stdout.strip())
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine2 = StepEngine(
        wf,
        runs_dir=runs_dir,
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: ResumingHarness(),
    )
    outcome = asyncio.run(engine2.run(only_task="TASK-1"))
    assert outcome.ok and outcome.resumed, outcome.error
    assert resumed_created_id == ["TASK-2", "TASK-3"]

    # None of the 4 journaled writes were repeated on the board; only the 5th (new) write executed.
    assert [c.task.id for c in board.created] == ["TASK-2", "TASK-3"]
    assert board.comments == [("TASK-1", "First comment")]
    assert board.label_edits == [("TASK-1", ["wip"], [])]
    assert sum(n.endswith("] First note") for n in board.get_task("TASK-1").meta["notes"]) == 1

    # Journal has 5 distinct BoardWriteEvent records (no duplicate events for the 4 replayed calls).
    events = EventJournal(runs_dir / outcome.run_id).read_events()
    writes = [ev for ev in events if isinstance(ev, BoardWriteEvent)]
    assert [(w.op, w.target_task_id) for w in writes] == [
        ("create", "TASK-2"),
        ("comment", "TASK-1"),
        ("note", "TASK-1"),
        ("label", "TASK-1"),
        ("create", "TASK-3"),
    ]


# ------------------------------------------------------------------ AC #3: adapter isolation & BACKLOG_CWD


def test_runner_adapters_contain_no_board_code_and_backlog_cwd_only_in_backlog_md() -> None:
    board_tokens = re.compile(r"\b(TaskProvider|BACKLOG_CWD|DOP_SOCKET|dopflow_backlog_md|dopflow_yaml|backlog)\b")
    runner_pkgs: list[Path] = []
    for pkg in sorted((REPO / "packages").glob("dopflow-*")):
        ep = tomllib.loads((pkg / "pyproject.toml").read_text(encoding="utf-8"))["project"].get("entry-points", {})
        if "dopflow.harnesses" in ep:
            runner_pkgs.append(pkg)
    assert runner_pkgs, "runner adapter distributions exist in workspace"

    for pkg in runner_pkgs:
        for py in sorted((pkg / "src").rglob("*.py")):
            text = py.read_text(encoding="utf-8")
            matches = board_tokens.findall(text)
            assert not matches, f"runner adapter {py} contains board-specific references: {matches}"

    # BACKLOG_CWD appears ONLY in packages/dopflow-backlog-md across src/ and packages/
    backlog_cwd_hits: list[Path] = []
    for root in (REPO / "src", REPO / "packages"):
        for py in sorted(root.rglob("*.py")):
            if "BACKLOG_CWD" in py.read_text(encoding="utf-8"):
                backlog_cwd_hits.append(py.relative_to(REPO))
    assert backlog_cwd_hits, "expected BACKLOG_CWD in backlog-md provider"
    for rel in backlog_cwd_hits:
        assert rel.parts[:2] == ("packages", "dopflow-backlog-md"), (
            f"BACKLOG_CWD leaked outside dopflow-backlog-md: {rel}"
        )


def test_resumed_run_via_journal_replay_log_records_board_writes(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    j = EventJournal(runs / "20261215-1200-abcd")
    j.append(RunStartedEvent(run_id=j.run_id, workflow="board-test", entry="build", only_task="TASK-1"))
    j.append(
        NodeStartedEvent(
            node_id="build/work", flow="build", step_id="work", module="work",
            node_type="agent", task_id="TASK-1", attempt=1, harness="claude", model="m",
        )
    )
    j.append(
        BoardWriteEvent(
            node_id="build/work",
            task_id="TASK-1",
            attempt=1,
            op="create",
            target_task_id="TASK-77",
            request_key="abc123",
            result={"id": "TASK-77"},
        )
    )
    replay = j.replay_log()
    rec = replay.executions["TASK-1::build/work"][0]
    assert len(rec.board_writes) == 1
    assert rec.board_writes[0].target_task_id == "TASK-77"


def test_parallel_lanes_with_real_yaml_provider_lose_no_writes(tmp_path: Path) -> None:
    from dopflow_yaml.provider import YamlTaskProvider

    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n"
        "  - id: TASK-1\n    title: One\n    status: ready\n"
        "  - id: TASK-2\n    title: Two\n    status: ready\n",
        encoding="utf-8",
    )
    provider = YamlTaskProvider(tasks_file)
    both_ready = asyncio.Event()
    arrived = 0

    class YamlParallelHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            nonlocal arrived
            tid = req.env["DOP_TASK_ID"]
            sock = req.env["DOP_SOCKET"]
            arrived += 1
            if arrived == 2:
                both_ready.set()
            await asyncio.wait_for(both_ready.wait(), timeout=BOUND_S)
            env = {**os.environ, "DOP_SOCKET": sock}
            procs = [
                await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "dopflow", "board", "create", "--title", f"yaml-{tid}-{i}",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
                )
                for i in range(4)
            ]
            outputs = await asyncio.gather(*(p.communicate() for p in procs))
            for proc, (_, err) in zip(procs, outputs, strict=True):
                assert proc.returncode == 0, err.decode()
            return SessionResult(ok=True, session_id=f"s-{tid}", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        _single_agent_workflow(concurrency=2),
        runs_dir=tmp_path / "runs",
        tasks=provider,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: YamlParallelHarness(),
    )
    outcome = asyncio.run(Scheduler(engine, tasks=provider, concurrency=2).run())
    assert outcome.ok, outcome
    reloaded = YamlTaskProvider(tasks_file)
    titles = {t.title for t in reloaded.list_tasks()}
    for tid in ("TASK-1", "TASK-2"):
        for i in range(4):
            assert f"yaml-{tid}-{i}" in titles
    assert len(reloaded.list_tasks()) == 10


def test_dop_board_works_with_backlog_md_provider_without_leaking_backlog_cwd(tmp_path: Path) -> None:
    from dopflow.testing import FakeStatusRule
    from dopflow_backlog_md.provider import BacklogMdProvider

    board_dir = tmp_path / ".backlog" / "tasks"
    board_dir.mkdir(parents=True)
    (board_dir / "task-0001 - Root.md").write_text(
        "---\nid: TASK-0001\ntitle: Root\nstatus: Ready\nlabels: []\n---\n\n## Description\nroot\n",
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def fake_cmd(args: Any, cwd: Path) -> str:
        argv = list(args)
        calls.append(argv)
        if argv[:2] == ["task", "create"]:
            (board_dir / "task-0002 - Child.md").write_text(
                "---\nid: TASK-0002\ntitle: Child from backlog\nstatus: To Do\nlabels:\n  - follow\n---\n",
                encoding="utf-8",
            )
            return "Created task TASK-0002\n"
        return "ok\n"

    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=fake_cmd)
    seen_env: dict[str, str] = {}
    created_id: list[str] = []

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            seen_env.update(req.env)
            res = _dop_board(req.env["DOP_SOCKET"], "create", "--title", "Child from backlog", "--label", "follow")
            assert res.exit_code == 0, res.output
            created_id.append(res.stdout.strip())
            assert _dop_board(req.env["DOP_SOCKET"], "comment", "From agent").exit_code == 0
            assert _dop_board(req.env["DOP_SOCKET"], "note", "Agent note").exit_code == 0
            assert _dop_board(req.env["DOP_SOCKET"], "label", "--add", "reviewed").exit_code == 0
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        _single_agent_workflow(),
        runs_dir=tmp_path / "runs",
        tasks=provider,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-0001"))
    assert outcome.ok, outcome.error
    assert "BACKLOG_CWD" not in seen_env
    assert created_id == ["TASK-0002"]
    assert any(c[:2] == ["task", "create"] for c in calls)
    assert any("--comment" in c and "From agent" in c for c in calls)
    assert any("--append-notes" in c and c[-1].endswith("node build/work] Agent note") for c in calls)
    assert any("--add-label" in c and "reviewed" in c for c in calls)


def test_failed_board_write_is_not_replayed_and_can_succeed_on_resume(tmp_path: Path) -> None:
    class FlakyCreateProvider(FakeTaskProvider):
        def __init__(self, tasks: list[dict[str, Any]]) -> None:
            super().__init__(tasks)
            self.fail_once = True

        def create_task(self, spec: TaskSpec) -> CreatedTask:
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("transient board lock")
            return super().create_task(spec)

    board = FlakyCreateProvider([{"id": "TASK-1", "title": "Root", "status": "ready"}])
    runs_dir = tmp_path / "runs"

    class FirstHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            res = _dop_board(req.env["DOP_SOCKET"], "create", "--title", "Retryable task")
            assert res.exit_code != 0
            assert "transient board lock" in res.output
            raise _Crash("stop after failed write")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    with pytest.raises(_Crash):
        asyncio.run(
            StepEngine(
                _single_agent_workflow(),
                runs_dir=runs_dir,
                tasks=board,
                workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
                harness_factory=lambda n: FirstHarness(),
            ).run(only_task="TASK-1")
        )

    created_on_resume: list[str] = []

    class SecondHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            res = _dop_board(req.env["DOP_SOCKET"], "create", "--title", "Retryable task")
            assert res.exit_code == 0, res.output
            created_on_resume.append(res.stdout.strip())
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=runs_dir,
            tasks=board,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: SecondHarness(),
        ).run(only_task="TASK-1")
    )
    assert outcome.ok and outcome.resumed, outcome.error
    assert created_on_resume == ["TASK-2"]
    assert board.get_task("TASK-2").title == "Retryable task"


def test_socket_permissions_long_tmpdir_and_no_task_provider_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep_tmp = tmp_path / ("a" * 50) / ("b" * 50)
    deep_tmp.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(deep_tmp))
    seen: dict[str, Any] = {}

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = Path(req.env["DOP_SOCKET"])
            seen["sock_len"] = len(str(sock).encode("utf-8"))
            seen["dir_mode"] = sock.parent.stat().st_mode & 0o777
            seen["sock_mode"] = sock.stat().st_mode & 0o777
            res = _dop_board(sock, "create", "--title", "No provider")
            seen["exit_code"] = res.exit_code
            seen["output"] = res.output
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs",
            tasks=None,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: Harness(),
        ).run(only_task="TASK-1")
    )
    assert outcome.ok, outcome.error
    assert seen["sock_len"] < 104
    assert seen["dir_mode"] == 0o700
    assert seen["sock_mode"] == 0o600
    assert seen["exit_code"] != 0
    assert "no task provider" in seen["output"].lower()


def test_labels_dropped_keeps_stdout_as_id_and_warns_on_stderr(tmp_path: Path) -> None:
    class DroppingProvider(FakeTaskProvider):
        def create_task(self, spec: TaskSpec) -> CreatedTask:
            dropped = [lab for lab in spec.labels if lab == "nope"]
            kept = [lab for lab in spec.labels if lab != "nope"]
            created = super().create_task(spec.model_copy(update={"labels": kept}))
            return CreatedTask(task=created.task, labels_dropped=dropped)

    board = DroppingProvider([{"id": "TASK-1", "title": "Root", "status": "ready"}])
    seen: dict[str, Any] = {}

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            res = _dop_board(req.env["DOP_SOCKET"], "create", "--title", "Child", "--label", "ok", "--label", "nope")
            seen["exit_code"] = res.exit_code
            seen["stdout"] = res.stdout.strip()
            seen["stderr"] = res.stderr
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs",
            tasks=board,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: Harness(),
        ).run(only_task="TASK-1")
    )
    assert outcome.ok, outcome.error
    assert seen["exit_code"] == 0
    assert seen["stdout"] == "TASK-2"
    assert "nope" in seen["stderr"]
    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    writes = [ev for ev in events if isinstance(ev, BoardWriteEvent)]
    assert writes[0].labels_dropped == ["nope"]
    assert "labels dropped nope" in format_event(writes[0])


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_step_can_create_tasks_and_requires_explicit_task_for_comments(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "wave-board",
            "entry": "build",
            "scheduler": {"land": "land"},
            "modules": {
                "triage": {"type": "agent", "prompt": "triage"},
                "work": {"type": "exec", "cmd": "true"},
                "merge": {"type": "exec", "cmd": "true"},
            },
            "flows": {
                "build": [
                    {"use": "triage"},
                    {"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"},
                ],
                "unit": [{"use": "work"}],
                "land": [{"use": "merge"}],
            },
        }
    )
    board = FakeTaskProvider([{"id": "TASK-1", "title": "Wave task", "status": "ready"}])
    seen: dict[str, Any] = {}

    class WaveHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = req.env["DOP_SOCKET"]
            r_no_task = _dop_board(sock, "comment", "missing task")
            r_with_task = _dop_board(sock, "comment", "--task", "TASK-1", "targeted wave comment")
            r_create = _dop_board(sock, "create", "--title", "From wave step")
            seen["no_task"] = (r_no_task.exit_code, r_no_task.output)
            seen["with_task"] = (r_with_task.exit_code, r_with_task.output)
            seen["create"] = (r_create.exit_code, r_create.stdout.strip())
            return SessionResult(ok=True, session_id="s-w", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    async def ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> Any:
        from dopflow.engine.nodes import ExecResult

        return ExecResult(0)

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda n: WaveHarness(),
        exec_runner=ok_exec,
    )
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok, outcome.error
    assert seen["no_task"][0] != 0 and "--task" in seen["no_task"][1]
    assert seen["with_task"][0] == 0
    assert seen["create"] == (0, "TASK-2")
    assert ("TASK-1", "targeted wave comment") in board.comments
    assert board.get_task("TASK-2").title == "From wave step"


def test_dop_bin_subprocess_in_lane_environment_reaches_board_broker(tmp_path: Path) -> None:
    from dopflow.harnesses.base import default_process_spawner

    board = FakeTaskProvider([{"id": "TASK-1", "title": "Root", "status": "ready"}])
    created_lines: list[str] = []

    class SpawningHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            proc = await default_process_spawner(
                ["/bin/sh", "-c", '"$DOP_BIN" board create --title "Created via DOP_BIN"'],
                cwd=req.cwd,
                env=req.env,
            )
            assert proc.returncode == 0, proc.stderr
            created_lines.extend(proc.lines)
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs",
            tasks=board,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: SpawningHarness(),
        ).run(only_task="TASK-1")
    )
    assert outcome.ok, outcome.error
    assert created_lines == ["TASK-2"]
    assert board.get_task("TASK-2").title == "Created via DOP_BIN"


def test_identical_writes_in_one_fresh_session_both_execute_and_report_handles_board_writes(tmp_path: Path) -> None:
    from dopflow.report import build_report

    board = FakeTaskProvider([{"id": "TASK-1", "title": "Root", "status": "ready"}])

    class DoubleCommentHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = req.env["DOP_SOCKET"]
            assert _dop_board(sock, "comment", "repeated").exit_code == 0
            assert _dop_board(sock, "comment", "repeated").exit_code == 0
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs",
            tasks=board,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: DoubleCommentHarness(),
        ).run(only_task="TASK-1")
    )
    assert outcome.ok, outcome.error
    assert board.comments == [("TASK-1", "repeated"), ("TASK-1", "repeated")]
    journal = EventJournal(tmp_path / "runs" / outcome.run_id)
    report = build_report(journal)
    assert report["outcome"] == "completed"
    assert len([e for e in journal.read_events() if isinstance(e, BoardWriteEvent)]) == 2


def test_dop_board_note_leaves_backlog_md_raw_status_and_labels_unchanged(tmp_path: Path) -> None:
    from dopflow.testing import FakeStatusRule
    from dopflow_backlog_md.provider import BacklogMdProvider

    board_dir = tmp_path / ".backlog" / "tasks"
    board_dir.mkdir(parents=True)
    # Unmapped raw status ("Custom Triage") falls back to canonical `todo`, and a `blocked` label
    # with no `status_map.blocked` would cause `set_status` to rewrite status or fail/add labels.
    (board_dir / "task-0001 - Root.md").write_text(
        "---\nid: TASK-0001\ntitle: Root\nstatus: Ready\nlabels: []\n---\n\n## Description\nroot\n",
        encoding="utf-8",
    )
    (board_dir / "task-0002 - Unmapped.md").write_text(
        "---\nid: TASK-0002\ntitle: Unmapped\nstatus: Custom Triage\nlabels:\n  - custom\n---\n\n## Description\nx\n",
        encoding="utf-8",
    )
    (board_dir / "task-0003 - Blocked.md").write_text(
        "---\nid: TASK-0003\ntitle: Blocked\nstatus: Custom Triage\nlabels:\n  - blocked\n---\n\n## Description\nx\n",
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def fake_cmd(args: Any, cwd: Path) -> str:
        calls.append(list(args))
        return "ok\n"

    provider = BacklogMdProvider(
        tmp_path,
        rules=FakeStatusRule(blocked_label="blocked"),
        command=fake_cmd,
        blocked_label=None,  # set_status("blocked") would fail without blocked_label or status_map.blocked
    )

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            sock = req.env["DOP_SOCKET"]
            assert _dop_board(sock, "note", "--task", "TASK-0002", "Keep custom status").exit_code == 0
            assert _dop_board(sock, "note", "--task", "TASK-0003", "Keep blocked task untouched").exit_code == 0
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs",
            tasks=provider,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: Harness(),
        ).run(only_task="TASK-0001")
    )
    assert outcome.ok, outcome.error

    note_calls = [c for c in calls if "--append-notes" in c and c[2] in {"TASK-0002", "TASK-0003"}]
    assert [c[:4] for c in note_calls] == [
        ["task", "edit", "TASK-0002", "--append-notes"],
        ["task", "edit", "TASK-0003", "--append-notes"],
    ]
    assert [c[4].split("] ", 1)[1] for c in note_calls] == ["Keep custom status", "Keep blocked task untouched"]
    assert provider.get_task("TASK-0002").meta["status_raw"] == "Custom Triage"
    assert provider.get_task("TASK-0002").labels == ["custom"]
    assert provider.get_task("TASK-0003").meta["status_raw"] == "Custom Triage"
    assert provider.get_task("TASK-0003").labels == ["blocked"]


def test_dop_board_note_uses_append_note_without_set_status_and_refuses_provider_without_it(tmp_path: Path) -> None:
    board = FakeTaskProvider([{"id": "TASK-1", "title": "Root", "status": "ready", "labels": ["keep"]}])

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            res = _dop_board(req.env["DOP_SOCKET"], "note", "Pure note")
            assert res.exit_code == 0, res.output
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs",
            tasks=board,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: Harness(),
        ).run(only_task="TASK-1")
    )
    assert outcome.ok, outcome.error
    # Only start (in_progress) and success (in_review) called set_status — never the note write!
    assert [u[2] for u in board.status_updates if u[2] == "Pure note"] == []
    [(noted, note)] = [n for n in board.notes if n[1].endswith("] Pure note")]
    assert noted == "TASK-1" and note.startswith("[run ")
    assert board.get_task("TASK-1").labels == ["keep"]

    # Provider without append_note fails cleanly rather than rewriting status
    class NoNoteProvider:
        name = "no-note"

        def __init__(self) -> None:
            self.capabilities: set[str] = set()

        def get_task(self, task_id: str) -> Task:
            return Task(id=task_id, title=task_id, status="ready")

        def set_status(self, *args: Any, **kwargs: Any) -> None:
            pass

        def edit_labels(self, *args: Any, **kwargs: Any) -> None:
            pass

        def add_comment(self, *args: Any, **kwargs: Any) -> None:
            pass

    seen: dict[str, Any] = {}

    class CheckNoNoteHarness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            res = _dop_board(req.env["DOP_SOCKET"], "note", "Should fail")
            seen["code"] = res.exit_code
            seen["out"] = res.output
            return SessionResult(ok=True, session_id="s-2", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome2 = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs2",
            tasks=NoNoteProvider(),  # type: ignore[arg-type]
            workspace=FakeWorkspaceProvider(tmp_path / "ws2", shared=False),
            harness_factory=lambda n: CheckNoNoteHarness(),
        ).run(only_task="TASK-1")
    )
    assert outcome2.ok, outcome2.error
    assert seen["code"] != 0
    assert "append_note" in seen["out"]


def test_broker_dispatches_journal_listener_on_event_loop_thread_and_survives_listener_error(tmp_path: Path) -> None:
    from dopflow.board import BoardBroker, CreateRequest, send_board_request
    from dopflow.journal import NodeCompletedEvent

    board = FakeTaskProvider([{"id": "TASK-1", "title": "Root", "status": "ready"}])
    loop_thread = threading.current_thread().ident
    listener_calls: list[tuple[str, int | None]] = []

    def on_event(ev: Any) -> None:
        listener_calls.append((ev.event, threading.current_thread().ident))

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            res = _dop_board(req.env["DOP_SOCKET"], "create", "--title", "On-loop check")
            assert res.exit_code == 0, res.output
            assert res.stdout.strip() == "TASK-2"
            return SessionResult(ok=True, session_id="s-1", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    outcome = asyncio.run(
        StepEngine(
            _single_agent_workflow(),
            runs_dir=tmp_path / "runs",
            tasks=board,
            workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
            harness_factory=lambda n: Harness(),
            on_journal_event=on_event,
        ).run(only_task="TASK-1")
    )
    assert outcome.ok, outcome.error
    board_calls = [(name, tid) for name, tid in listener_calls if name == "board_write"]
    assert board_calls == [("board_write", loop_thread)]
    # board_write reaches the listener before node_completed
    names = [name for name, _ in listener_calls]
    assert names.index("board_write") < names.index("node_completed")
    assert any(isinstance(ev, NodeCompletedEvent) for ev in EventJournal(tmp_path / "runs" / outcome.run_id).read_events())

    # Even when a journal listener raises on a synchronous broker without an event loop,
    # the broker still sends back ok=True with the real task ID after journaling the write.
    def exploding_listener(ev: Any) -> None:
        raise RuntimeError("listener exploded")

    j = EventJournal(tmp_path / "runs" / "20261215-1300-beef", listener=exploding_listener)
    with BoardBroker(
        tasks=board,
        journal=j,
        node_id="build/work",
        task_id="TASK-1",
        default_target_task="TASK-1",
        attempt=1,
        lock=threading.Lock(),
    ) as sock:
        reply = send_board_request(sock, CreateRequest(spec=TaskSpec(title="Survives listener error")))
    assert reply.ok is True
    assert reply.result["id"] == "TASK-3"
    assert len([e for e in j.read_events() if isinstance(e, BoardWriteEvent) and e.target_task_id == "TASK-3"]) == 1



