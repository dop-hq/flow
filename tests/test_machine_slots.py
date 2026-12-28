"""`max_concurrent` of an account and the counts under `locks` hold across the dop processes of a
machine: each process holds a locked file per slot it uses."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from test_scheduler import Sessions, _engine, _policy, _tasks, _workflow
from typer.testing import CliRunner
from waits import journaled, until

from dopflow import slots
from dopflow.cli import app
from dopflow.engine import ExecResult
from dopflow.engine.locks import TrackedLock
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    LockAcquiredEvent,
    LockHolder,
    LockWaitingEvent,
    NodeStartedEvent,
)
from dopflow.protocols import RateWindow
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler
from dopflow.schema import PolicySpec
from dopflow.slots import MachineSlots, machine_slots, slots_dir

HELPER = Path(__file__).with_name("slot_process.py")


def _holder(run_id: str, task_id: str = "T-1", node_id: str = "build/work") -> LockHolder:
    return LockHolder(run_id=run_id, task_id=task_id, node_id=node_id)


def _wait(reached: Callable[[], object], what: str, *, timeout: float = 60) -> None:
    end = time.monotonic() + timeout
    while not reached():
        assert time.monotonic() < end, f"timed out after {timeout}s waiting for {what}"
        time.sleep(0.02)


def _events(runs_dir: Path, kind: type) -> list[Any]:
    """The events of `kind` in the journals under `runs_dir`."""
    journals = [EventJournal(p.parent) for p in sorted(runs_dir.glob("*/events.jsonl"))]
    return [e for j in journals for e in j.read_events() if isinstance(e, kind)]


class Processes:
    """Real dop processes (`slot_process.py`) that share `root` and the machine's slots."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.started: list[subprocess.Popen[bytes]] = []

    def spawn(self, label: str, *, env: dict[str, str] | None = None, **spec: Any) -> subprocess.Popen[bytes]:
        spec = {"root": str(self.root), "label": label, **spec}
        with (self.root / f"{label}.log").open("wb") as out:
            proc = subprocess.Popen(
                [sys.executable, str(HELPER), json.dumps(spec)],
                stdout=out,
                stderr=subprocess.STDOUT,
                env={**os.environ, **(env or {})},
            )
        self.started.append(proc)
        return proc

    def go(self, *labels: str) -> None:
        for label in labels:
            (self.root / f"go-{label}").touch()

    def running(self, label: str = "") -> list[str]:
        marks = self.root / "running"
        return sorted(p.name for p in marks.iterdir() if p.name.startswith(label)) if marks.is_dir() else []

    def peak(self) -> int:
        return max(int(line) for line in (self.root / "peaks").read_text(encoding="utf-8").split())

    def journals(self, label: str) -> list[EventJournal]:
        runs = self.root / label / "runs"
        return [EventJournal(p.parent) for p in sorted(runs.glob("*/events.jsonl"))]

    def waits(self, label: str) -> list[LockWaitingEvent]:
        return [e for j in self.journals(label) for e in j.read_events() if isinstance(e, LockWaitingEvent)]

    def ended(self, label: str, proc: subprocess.Popen[bytes]) -> None:
        assert proc.wait(timeout=90) == 0, (self.root / f"{label}.log").read_text(encoding="utf-8")


@pytest.fixture
def procs(tmp_path: Path) -> Iterator[Processes]:
    found = Processes(tmp_path)
    try:
        yield found
    finally:
        for proc in found.started:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)


# ------------------------------------------------------------------ #1 accounts across processes


def test_two_processes_never_run_more_sessions_than_max_concurrent(procs: Processes) -> None:
    a = procs.spawn("a", tasks=["A-1", "A-2", "A-3"], max_concurrent=2)
    _wait(lambda: len(procs.running("a-")) == 2, "a's two sessions")
    b = procs.spawn("b", tasks=["B-1", "B-2"], max_concurrent=2)
    _wait(lambda: len(procs.waits("b")) >= 2, "b waiting for both slots")
    assert not procs.running("b-")

    # the wait names the runs that hold the account's slots, runs of another repository
    holding = {j.run_id for j in procs.journals("a")}
    wait = procs.waits("b")[0]
    assert (wait.kind, wait.lock) == ("account", "acct")
    assert wait.holders and {h.run_id for h in wait.holders} <= holding
    assert {h.node_id for h in wait.holders} == {"build/work"}

    procs.go("a", "b")
    procs.ended("a", a)
    procs.ended("b", b)
    assert procs.peak() == 2
    for journal in procs.journals("b"):
        kinds = [type(e) for e in journal.read_events()]
        if LockWaitingEvent in kinds:
            assert kinds.index(LockWaitingEvent) < kinds.index(LockAcquiredEvent) < kinds.index(NodeStartedEvent)


def test_each_process_admits_against_its_own_count(procs: Processes) -> None:
    a = procs.spawn("a", tasks=["A-1", "A-2"], max_concurrent=1)
    _wait(lambda: len(procs.running("a-")) == 1, "a's one session")
    b = procs.spawn("b", tasks=["B-1", "B-2", "B-3"], max_concurrent=3)
    _wait(lambda: len(procs.running("b-")) == 2 and procs.waits("b"), "b up to its count of 3 over all processes")
    assert len(procs.running()) == 3
    procs.go("a", "b")
    procs.ended("a", a)
    procs.ended("b", b)


# ------------------------------------------------------------------ #2 lock names across processes


def test_a_lock_of_the_policy_admits_its_count_across_processes(procs: Processes) -> None:
    a = procs.spawn("a", tasks=["A-1"], lock="tests", locks={"tests": 1})
    _wait(lambda: procs.running("a-"), "a's node")
    b = procs.spawn("b", tasks=["B-1"], lock="tests", locks={"tests": 1})
    _wait(lambda: procs.waits("b"), "b waiting for the lock")
    assert not procs.running("b-")
    [wait] = procs.waits("b")
    [holder] = wait.holders
    assert (wait.kind, wait.lock, holder.task_id, holder.node_id) == ("lock", "tests", "A-1", "build/work")
    assert holder.run_id == procs.journals("a")[0].run_id

    procs.go("a", "b")
    procs.ended("a", a)
    procs.ended("b", b)
    assert procs.peak() == 1


def test_a_lock_the_policy_does_not_list_counts_within_its_process(procs: Processes) -> None:
    a = procs.spawn("a", tasks=["A-1"], lock="base")
    _wait(lambda: procs.running("a-"), "a's node")
    b = procs.spawn("b", tasks=["B-1"], lock="base")
    _wait(lambda: procs.running("b-"), "b's node beside a's")
    assert not procs.waits("b")
    procs.go("a", "b")
    procs.ended("a", a)
    procs.ended("b", b)


# ------------------------------------------------------------------ #3 a holder that died


def test_a_slot_of_a_killed_process_is_free_without_cleanup(procs: Processes) -> None:
    a = procs.spawn("a", tasks=["A-1"], max_concurrent=1)
    _wait(lambda: procs.running("a-"), "a's session")
    b = procs.spawn("b", tasks=["B-1"], max_concurrent=1)
    _wait(lambda: procs.waits("b"), "b waiting")
    procs.go("b")
    a.send_signal(signal.SIGKILL)
    a.wait(timeout=30)
    procs.ended("b", b)
    assert [e for e in procs.journals("b")[0].read_events() if isinstance(e, NodeStartedEvent)]


def test_a_child_of_a_holder_does_not_keep_its_slot() -> None:
    slots = machine_slots()
    assert slots is not None
    held = slots.take("account", "acct", 1, _holder("r-1"))
    assert held is not None
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], close_fds=False)
    try:
        held.release()
        again = slots.take("account", "acct", 1, _holder("r-2"))
        assert again is not None
        again.release()
    finally:
        child.kill()
        child.wait(timeout=30)


# ------------------------------------------------------------------ the quota probe of a waiting node


class UsageProbe:
    """A runner adapter whose live usage read blocks, as a runner's probe does: it notes each read
    made on the thread of a running event loop while a node waits for a slot."""

    def __init__(self) -> None:
        self.waiting = False
        self.on_loop = 0
        self.off_loop = 0

    def __call__(self, harness: str) -> UsageProbe:
        return self

    def fixes_effort(self, model: str) -> bool:
        return False

    def default_effort(self, tier: str | None) -> str | None:
        return None

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.off_loop += self.waiting
        else:
            self.on_loop += self.waiting
        return RateWindow(five_hour_util=0.1)

    def listen(self, event: JournalEvent) -> None:
        if isinstance(event, LockWaitingEvent):
            self.waiting = True
        elif isinstance(event, LockAcquiredEvent):
            self.waiting = False


def _probed_router(probe: UsageProbe, bucket: str | None) -> PolicyRouter:
    """A router over one account of one slot; with `bucket` every pick reads the live usage, without
    it until a session reports a window."""
    account = {"harness": "claude", "max_concurrent": 1, "quota_bucket": bucket, "models": {"session": "opus"}}
    policy = PolicySpec.model_validate({"accounts": {"acct": account}, "routes": {"task": ["acct"]}})
    return PolicyRouter(policy, adapter_of=probe)


@pytest.mark.parametrize("bucket", ["gemini", None])
def test_a_waiting_node_never_reads_the_usage_on_the_event_loop(
    bucket: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dopflow.slots.POLL_S", 0.02)
    probe = UsageProbe()
    other = MachineSlots(slots_dir())  # another process of the machine
    held = other.take("account", "acct", 1, _holder("elsewhere-1"))
    assert held is not None
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    engine = _engine(_workflow(), tmp_path, tasks, Sessions(), router=_probed_router(probe, bucket))
    engine.on_journal_event = probe.listen
    runs = tmp_path / "runs"

    async def scenario() -> None:
        nonlocal held
        running = asyncio.create_task(Scheduler(engine, tasks=tasks).run())
        await until(lambda: journaled(runs, LockWaitingEvent), "the node waiting for the slot")
        reads = probe.off_loop
        await until(lambda: probe.off_loop >= reads + 3, "the windows read while the node waits")
        # another holder is another `lock_waiting` event, at which the scheduler writes its state
        assert held is not None
        held.release()
        held = other.take("account", "acct", 1, _holder("elsewhere-2"))
        assert held is not None
        await until(lambda: len(_events(runs, LockWaitingEvent)) == 2, "the new holder journaled")
        held.release()
        assert (await running).ok

    asyncio.run(scenario())
    assert probe.on_loop == 0


def test_a_node_waiting_for_its_sticky_account_never_reads_the_usage_on_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dopflow.slots.POLL_S", 0.02)
    probe = UsageProbe()
    held = MachineSlots(slots_dir()).take("account", "acct", 1, _holder("elsewhere-1"))
    assert held is not None
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    engine = _engine(_workflow(), tmp_path, tasks, Sessions(), router=_probed_router(probe, "gemini"))
    journal = EventJournal(tmp_path / "runs" / "r-1")

    async def scenario() -> None:
        waiting = asyncio.create_task(
            engine._wait_for_sticky_account("acct", nid="build/impl", task_id="T-1", journal=journal)
        )
        await until(lambda: journaled(tmp_path / "runs", LockWaitingEvent), "the node waiting for the slot")
        probe.waiting = True
        reads = probe.off_loop
        await until(lambda: probe.off_loop >= reads + 3, "the windows read while the node waits")
        held.release()
        await waiting

    asyncio.run(scenario())
    assert probe.on_loop == 0


# ------------------------------------------------------------------ nested runs and an unusable directory


def test_a_run_inside_a_step_never_waits_for_the_slots_of_the_machine(procs: Processes) -> None:
    a = procs.spawn("a", tasks=["A-1"], max_concurrent=1)
    _wait(lambda: procs.running("a-"), "a's session")
    procs.go("b")
    b = procs.spawn("b", tasks=["B-1"], max_concurrent=1, env={"DOP_RUN_ID": "20261227-0000-aaaa"})
    procs.ended("b", b)
    assert procs.running("a-") and not procs.waits("b")
    procs.go("a")
    procs.ended("a", a)


def test_a_step_names_its_run_in_its_environment(tmp_path: Path) -> None:
    seen: dict[str, str] = {}
    sessions = Sessions()

    async def session(req: Any) -> None:
        seen["agent"] = req.env["DOP_RUN_ID"]

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        seen["exec"] = env["DOP_RUN_ID"]
        return ExecResult(0)

    sessions.hooks["T-1"] = session
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    engine = _engine(_workflow(), tmp_path, tasks, sessions, exec_runner=exec_runner)
    assert asyncio.run(Scheduler(engine, tasks=tasks).run()).ok
    [run] = [p.parent.name for p in (tmp_path / "runs").glob("*/events.jsonl")]
    assert seen == {"agent": run, "exec": run}


def test_a_slots_directory_that_cannot_be_written_warns_once_and_counts_in_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "state"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocker))
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    sessions = Sessions()
    engine = _engine(_workflow(), tmp_path, tasks, sessions, router=PolicyRouter(_policy(max_concurrent=1)))
    with caplog.at_level(logging.WARNING, logger="dopflow.slots"):
        assert asyncio.run(Scheduler(engine, tasks=tasks).run()).ok
    assert sessions.peak == 1
    assert len([r for r in caplog.records if r.name == "dopflow.slots"]) == 1


# ------------------------------------------------------------------ the slot files


def test_the_slots_directory_is_private_and_a_name_never_leaves_it() -> None:
    slots = machine_slots()
    assert slots is not None
    names = ["..", ".", "../../escape", "a/b", "x" * 400, "y" * 400, "ü\n"]
    held = [slots.take("lock", name, 1, _holder("r-1")) for name in names]
    assert all(h is not None for h in held)
    root = slots_dir()
    assert root == Path(os.environ["XDG_STATE_HOME"]) / "dopflow" / "slots"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert len(list(root.iterdir())) == len(names)
    assert sorted(p.name for p in root.parent.iterdir()) == ["slots"]
    for name in names:
        assert slots.take("lock", name, 1, _holder("r-2")) is None, name
    for slot in held:
        assert slot is not None
        slot.release()


@pytest.mark.parametrize("state_home", ["", "relative/state"])
def test_without_an_absolute_xdg_state_home_the_slots_are_under_the_home(
    state_home: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", state_home)
    assert slots_dir() == tmp_path / ".local" / "state" / "dopflow" / "slots"


def test_the_count_covers_every_slot_held_also_above_the_own_count() -> None:
    wide, narrow = MachineSlots(slots_dir()), MachineSlots(slots_dir())
    first, second, third = (wide.take("lock", "tests", 3, _holder(f"r-{i}")) for i in range(3))
    assert first and second and third
    first.release()
    second.release()
    one = narrow.take("lock", "tests", 2, _holder("n-1"))
    assert one is not None  # only the third is held
    assert narrow.take("lock", "tests", 2, _holder("n-2")) is None
    assert wide.take("lock", "tests", 3, _holder("r-3")) is not None


def test_a_record_of_a_slot_file_is_read_as_text_from_outside() -> None:
    slots = MachineSlots(slots_dir())
    assert slots.take("lock", "tests", 1, _holder("r-1")) is not None
    [path] = slots_dir().glob("*/*.slot")

    path.write_text(json.dumps({"run_id": "r\x1b[31m\n-2\ud800\u202e", "task_id": 7}), encoding="utf-8")
    [holder] = slots.holders("lock", "tests")
    assert (holder.run_id, holder.task_id, holder.node_id) == ("r[31m-2", None, None)

    for garbage in ("", "[1]", "{", "[" * 100_000, json.dumps({"run_id": "x" * 100_000}), '{"task_id": "T-1"}'):
        path.write_text(garbage, encoding="utf-8")
        assert slots.holders("lock", "tests") == []
        assert slots.held("lock", "tests") == 1


# ------------------------------------------------------------------ #4 dop status


def test_status_shows_the_slots_in_use_by_all_runs(procs: Processes, tmp_path: Path) -> None:
    a = procs.spawn("a", tasks=["A-1", "A-2"], max_concurrent=3)
    _wait(lambda: len(procs.running("a-")) == 2, "a's sessions")
    lock = procs.spawn("l", tasks=["L-1"], lock="tests", locks={"tests": 1})
    _wait(lambda: procs.running("l-"), "l's node")
    b = procs.spawn("b", tasks=["B-1"], max_concurrent=3)
    _wait(lambda: procs.running("b-"), "b's session")
    runner = CliRunner()

    runs_dir = str(tmp_path / "b" / "runs")
    result = runner.invoke(app, ["status", "--json", "--runs-dir", runs_dir])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    slots = {(s["kind"], s["name"]): s for s in data["slots"]}
    assert slots["account", "acct"]["in_use"] == 3
    assert slots["lock", "tests"]["in_use"] == 1
    named = {h["task_id"] for h in slots["account", "acct"]["holders"]}
    assert named == {"A-1", "A-2", "B-1"}
    [account] = data["accounts"]
    assert account["active"] == 3

    res = runner.invoke(app, ["status", "--runs-dir", runs_dir], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "3/3" in out and "account acct" in out and "lock tests" in out, res.output
    assert procs.journals("l")[0].run_id in out, res.output

    procs.go("a", "b", "l")
    for label, proc in (("a", a), ("b", b), ("l", lock)):
        procs.ended(label, proc)
    after = runner.invoke(app, ["status", "--json", "--runs-dir", runs_dir])
    assert "slots" not in json.loads(after.output)


def test_status_names_the_slots_of_the_machine_also_with_no_run_of_its_own(tmp_path: Path) -> None:
    held = MachineSlots(slots_dir()).take("lock", "tests", 1, _holder("elsewhere-1"))
    assert held is not None
    result = CliRunner().invoke(app, ["status", "--json", "--runs-dir", str(tmp_path / "runs")])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["workflow"] is None and data["units"] == []
    assert [(s["kind"], s["name"], s["in_use"]) for s in data["slots"]] == [("lock", "tests", 1)]
    held.release()


def test_reading_the_slots_writes_nothing(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["status", "--json", "--runs-dir", str(tmp_path / "runs")])
    assert result.exit_code == 0, result.output
    assert not slots_dir().exists()


def test_a_lock_gives_its_slot_of_the_machine_back_when_the_node_ends() -> None:
    slots = machine_slots()
    assert slots is not None
    lock = TrackedLock(1, shared=(slots, "tests"))

    async def node(name: str) -> None:
        async with lock.hold(_holder("r-1", node_id=name), waiting=lambda _: None, acquired=lambda: None) as held:
            assert held.slot is not None and held.slot.path is not None
            assert slots.held("lock", "tests") == 1

    async def two_nodes() -> None:
        await node("build/one")
        assert slots.held("lock", "tests") == 0
        await asyncio.wait_for(node("build/two"), timeout=30)

    asyncio.run(two_nodes())
    assert slots.held("lock", "tests") == 0


def test_a_slots_directory_with_a_wider_mode_is_made_private() -> None:
    root = slots_dir()
    root.mkdir(parents=True)
    root.chmod(0o755)
    slot = MachineSlots(root).take("lock", "tests", 1, _holder("r-1"))
    assert slot is not None
    slot.release()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


# ------------------------------------------------------------------ release


@pytest.mark.parametrize("ended", ["one", "two", "three"])
def test_a_release_frees_the_slot_of_the_holder_that_ended(ended: str) -> None:
    router = PolicyRouter(_policy(max_concurrent=3))
    for run_id in ("one", "two", "three"):
        assert router.try_reserve("acct", holder=_holder(run_id))

    router.release("acct", holder=_holder(ended))

    machine = machine_slots()
    assert machine is not None
    assert {h.run_id for h in machine.holders("account", "acct")} == {"one", "two", "three"} - {ended}


@pytest.mark.parametrize("nested", [False, True], ids=["machine", "nested in a step"])
def test_a_release_wakes_a_waiter_of_the_same_process_at_once(monkeypatch: pytest.MonkeyPatch, nested: bool) -> None:
    monkeypatch.setattr(slots, "POLL_S", 3600)  # only the release can wake the waiter
    if nested:
        monkeypatch.setenv("DOP_RUN_ID", "20261227-0000-aaaa")
    router = PolicyRouter(_policy(max_concurrent=1))
    assert router.try_reserve("acct", holder=_holder("one"))

    async def scenario() -> None:
        waiter = asyncio.ensure_future(router.wait_for_release())
        await asyncio.sleep(0)
        router.release("acct", holder=_holder("one"))
        await asyncio.wait_for(waiter, timeout=10)

    asyncio.run(scenario())
