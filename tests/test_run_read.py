"""`dopflow.plugin`'s read access to run directories: waves, runs, attempts, prompts and logs."""

import json
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from dopflow.harnesses import register_harness, unregister_harness
from dopflow.ownership import run_lock
from dopflow.plugin import (
    LogStep,
    read_attempt_log,
    read_attempt_prompt,
    read_experiments,
    read_run,
    read_wave,
    run_is_live,
)
from dopflow.testing import FakeRunnerAdapter

WAVE = "20261201-1000-aaaa"
UNIT = "20261201-1001-bbbb"

WORKFLOW = """\
version: 1
name: w
entry: wave
tasks:
  provider: not-installed-here
scheduler:
  land: land
modules:
  implement: {type: agent, prompt: p.md, access: worktree-write}
  gate: {type: exec, cmd: "true"}
  review: {type: agent, prompt: r.md, access: read-only, outputs: [review.findings]}
  merge: {type: exec, cmd: "true", lock: base}
  broken: {type: nonsense}
flows:
  wave:
    - {id: lanes, type: pool, items: wave.units, run: build}
  build:
    - use: implement
    - use: gate
      on_fail: {goto: implement, session: resume, max: 2}
    - use: review
      when: "'x' in task.labels"
      on_findings: {goto: implement, max: 4, stop_on_stagnation: true, exhausted: pass}
  land:
    - use: merge
"""


def _event(event: str, ts: str, **fields: Any) -> dict[str, Any]:
    return {"ts": f"2026-12-01T10:{ts}.000000Z", "event": event, **fields}


def _write(run_dir: Path, *events: dict[str, Any]) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(e) + "\n" for e in events)


def _start(step: str, ts: str, *, attempt: int = 1, node_type: str = "agent", **fields: Any) -> dict[str, Any]:
    agent = node_type == "agent"
    return _event(
        "node_started", ts, node_id=f"build/{step}", flow="build", step_id=step, module=step, node_type=node_type,
        task_id="T-1", attempt=attempt, harness="fake" if agent else None, model="m" if agent else None,
        prompt_path=f"artifacts/prompt-{step}-{attempt}.md" if agent else None,
        log_path=f"logs/build_{step}-{attempt}.{'jsonl' if agent else 'log'}", **fields,
    )


def _end(step: str, ts: str, **fields: Any) -> dict[str, Any]:
    return _event("node_completed", ts, node_id=f"build/{step}", task_id="T-1", **fields)


@pytest.fixture
def runs(tmp_path: Path) -> Path:
    """A wave of one unit whose run implements, fails its gate once, waits for a quota reset, then
    passes the gate and loops once from review."""
    wave_dir = tmp_path / WAVE
    (wave_dir / "artifacts").mkdir(parents=True)
    (wave_dir / "artifacts" / "workflow-1.yaml").write_text(WORKFLOW, encoding="utf-8")
    source = {"path": "w.yaml", "sha256": "0", "copy_path": "artifacts/workflow-1.yaml"}
    _write(
        wave_dir,
        _event("run_started", "00:00", run_id=WAVE, workflow="w", entry="wave", wave_units=["T-1"], workflow_file=source),
        _event("pool_started", "00:01", node_id="wave/lanes", units=["T-1"]),
        _event("unit_run_started", "00:02", node_id="wave/lanes", unit="T-1", run_id=UNIT, lane="lane-T-1"),
    )
    unit = tmp_path / UNIT
    (unit / "artifacts").mkdir(parents=True)
    (unit / "logs").mkdir()
    (unit / "artifacts" / "prompt-implement-1.md").write_text("Build it.", encoding="utf-8")
    (unit / "logs" / "build_gate-1.log").write_text("FAILED test_x\n\n1 failed\n", encoding="utf-8")
    _write(
        unit,
        _event("run_started", "00:03", run_id=UNIT, workflow="w", entry="build", wave_run=WAVE, only_task="T-1"),
        _start("implement", "00:04"),
        _end("implement", "05:00", cost_usd=1.5, tokens=100, duration_ms=296_000, outputs={"implement.summary": "done"}),
        _start("gate", "05:01", node_type="exec"),
        _event("node_failed", "06:00", node_id="build/gate", task_id="T-1", error="exit 1", cmd="pytest", exit_code=1),
        _event("edge_taken", "06:00", node_id="build/gate", task_id="T-1", flow="build", step_id="gate",
               edge="on_fail", target="implement", count=1),
        _start("implement", "06:01", attempt=2),
        _event("node_waiting", "06:30", node_id="build/implement", task_id="T-1", reason="quota 99%",
               resets_at=1_800_000_000, cost_usd_estimated=0.25),
        _start("implement", "09:00", attempt=2),
    )
    return tmp_path


def test_a_wave_reads_its_units_its_unit_runs_and_the_workflow_it_journaled_even_with_a_provider_not_installed(runs: Path) -> None:
    wave = read_wave(runs)
    assert wave is not None and not wave.live
    assert wave.wave.run_id == WAVE
    assert [(u.id, u.pool, u.tasks, u.run_id, u.lane, u.status) for u in wave.units] == [
        ("T-1", "wave/lanes", ["T-1"], UNIT, "lane-T-1", "running")
    ]
    assert [r.run_id for r in wave.runs] == [UNIT]
    assert wave.workflow is not None and wave.workflow.land == "land"
    assert list(wave.workflow.flows) == ["wave", "build", "land"]
    gate, review = wave.workflow.flows["build"][1:]
    assert (gate.type, gate.on_fail and (gate.on_fail.goto, gate.on_fail.max, gate.on_fail.session)) == (
        "exec", ("implement", 2, "resume")
    )
    assert review.when == "'x' in task.labels" and review.access == "read-only"
    assert review.on_findings is not None and review.on_findings.stop_on_stagnation
    assert wave.workflow.flows["wave"][0].run == "build"
    assert wave.workflow.flows["land"][0].lock == "base"
    assert read_wave(runs, UNIT) == read_wave(runs, WAVE) == wave


def test_a_run_reads_each_attempt_in_start_order_with_its_end_and_edge(runs: Path) -> None:
    run = read_run(runs, UNIT)
    assert run.wave_run == WAVE and run.tasks == ["T-1"]
    first, gate, second = run.attempts
    assert (first.ref, first.status, first.ended_at, first.cost_usd, first.runner) == (
        f"{UNIT}/T-1/implement#1", "completed", "2026-12-01T10:05:00.000000Z", 1.5, "fake:m"
    )
    assert first.outputs == {"implement.summary": "done"} and first.has_prompt and not first.has_log
    assert (gate.status, gate.cmd, gate.exit_code, gate.error, gate.runner) == ("failed", "pytest", 1, "exit 1", None)
    assert gate.edge is not None and (gate.edge.edge, gate.edge.target, gate.edge.count) == ("on_fail", "implement", 1)
    # the start after the quota wait continues attempt 2: one attempt, running again, estimate kept apart
    assert (second.attempt, second.status, second.waiting, second.cost_usd, second.cost_usd_estimated) == (
        2, "running", None, None, 0.25
    )
    assert second.started_at == "2026-12-01T10:06:01.000000Z"


def test_a_waiting_attempt_says_what_it_waits_for(runs: Path) -> None:
    _write(runs / UNIT, _event("node_waiting", "09:30", node_id="build/implement", task_id="T-1", reason="quota 99%",
                               resets_at=1_800_000_000))
    last = read_run(runs, UNIT).attempts[-1]
    assert (last.status, last.waiting, last.resets_at) == ("waiting", "quota 99%", 1_800_000_000)


def _at(ts: str) -> str:
    return f"2026-12-01T10:{ts}.000000Z"


def test_a_run_that_dies_while_an_attempt_waits_tells_when_its_last_event_was(runs: Path) -> None:
    _write(runs / UNIT, _event("node_waiting", "09:30", node_id="build/implement", task_id="T-1", reason="quota 99%"))
    run = read_run(runs, UNIT)
    first, gate, second = run.attempts
    assert run.finished_at is None and run.last_event_at == _at("09:30")
    assert (second.ended_at, second.last_event_at) == (None, _at("09:30"))
    # an ended attempt keeps its end, whatever follows of its step
    assert [first.last_event_at, gate.last_event_at] == [first.ended_at, gate.ended_at] == [_at("05:00"), _at("06:00")]


def test_a_run_that_dies_after_a_resume_tells_when_its_last_event_was(runs: Path) -> None:
    second = read_run(runs, UNIT).attempts[-1]  # started 06:01, waited 06:30, continued 09:00
    assert (second.started_at, second.last_event_at) == (_at("06:01"), _at("09:00"))
    _write(runs / UNIT, _event("session_bound", "09:02", node_id="build/implement", task_id="T-1", session_id="s"))
    assert read_run(runs, UNIT).attempts[-1].last_event_at == _at("09:02")


def test_an_event_of_another_attempt_does_not_move_an_open_attempts_last_event(runs: Path) -> None:
    _write(
        runs / UNIT,
        _event("route_fallback", "10:00", node_id="build/implement", task_id="T-1", route="task", account="b", reason="busy"),
        _start("implement", "10:01", attempt=3),
        _event("snapshot_taken", "10:02", node_id="build/implement", task_id="T-1", module="implement", attempt=2, ref="r"),
    )
    run = read_run(runs, UNIT)
    assert [a.last_event_at for a in run.attempts[-2:]] == [_at("09:00"), _at("10:01")]
    assert run.last_event_at == _at("10:02")


def test_a_wave_run_tells_its_last_event_though_it_belongs_to_no_attempt(runs: Path) -> None:
    wave = read_wave(runs)
    assert wave is not None and wave.wave.attempts == [] and wave.wave.last_event_at == _at("00:02")


def test_an_attempts_prompt_is_read_as_it_was_sent_and_none_for_an_exec_attempt(runs: Path) -> None:
    assert read_attempt_prompt(runs, UNIT, "build/implement", 1, "T-1") == "Build it."
    assert read_attempt_prompt(runs, UNIT, "build/gate", 1, "T-1") is None
    assert read_attempt_prompt(runs, UNIT, "build/implement", 2, "T-1") is None  # its file is gone
    with pytest.raises(LookupError):
        read_attempt_prompt(runs, UNIT, "build/review", 1, "T-1")


def test_run_ids_name_only_directories_under_the_runs_dir(runs: Path) -> None:
    for bad in ("..", f"../{runs.name}/{UNIT}", "nope", ""):
        with pytest.raises(LookupError):
            read_run(runs, bad)


@pytest.fixture
def fake_harness() -> Iterator[Any]:
    def register(reader: Any) -> None:
        register_harness("fake", lambda **_: FakeRunnerAdapter("fake", reader=reader))

    yield register
    unregister_harness("fake")


def _steps(lines: Sequence[str]) -> list[LogStep]:
    return [LogStep.model_validate_json(line) for line in lines]


def test_an_attempts_log_reads_through_its_harness_or_as_raw_lines(runs: Path, fake_harness: Any) -> None:
    fake_harness(_steps)
    assert read_attempt_log(runs, UNIT, "build/implement", 1, "T-1") is None
    steps = [LogStep(kind="session", title="m"), LogStep(kind="tool", title="Bash", text="ls", output="a")]
    (runs / UNIT / "logs" / "build_implement-1.jsonl").write_text(
        "".join(s.model_dump_json() + "\n" for s in steps), encoding="utf-8"
    )
    log = read_attempt_log(runs, UNIT, "build/implement", 1, "T-1")
    assert log is not None and log.harness == "fake" and log.steps == steps and log.lines is None
    gate = read_attempt_log(runs, UNIT, "build/gate", 1, "T-1")
    assert gate is not None and gate.steps is None and gate.lines == ["FAILED test_x", "1 failed"]


def test_a_run_reads_the_arms_of_its_tasks_from_the_policy_and_from_experiment_outputs(runs: Path) -> None:
    _write(
        runs / UNIT,
        _start("review", "10:00", experiment="seats", arm="pair", account="seat-b"),
        _end("review", "11:00", outputs={"experiment.plan": "reviewed", "review.findings": []}),
    )
    run = read_run(runs, UNIT)
    review = run.attempts[-1]
    assert (review.experiment, review.arm, review.account) == ("seats", "pair", "seat-b")
    assert run.attempts[0].experiment is None and run.attempts[0].arm is None
    assert run.experiments == {"T-1": {"seats": "pair", "plan": "reviewed"}}


def test_the_policy_experiments_read_with_their_arms(tmp_path: Path) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        """\
accounts:
  seat-a: {harness: claude}
  seat-b: {harness: claude}
experiments:
  seats:
    applies_to: task
    hypothesis: a second seat lands more tasks
    min_samples_per_arm: 4
    arms:
      solo: {account: seat-a}
      pair: {account: seat-b, model: opus, weight: 30}
""",
        encoding="utf-8",
    )
    seats = read_experiments(policy)["seats"]
    assert (seats.applies_to, seats.enabled, seats.hypothesis, seats.min_samples_per_arm) == (
        "task", True, "a second seat lands more tasks", 4
    )
    assert {k: (a.account, a.weight, a.model, a.flow) for k, a in seats.arms.items()} == {
        "solo": ("seat-a", 50, None, None),
        "pair": ("seat-b", 30, "opus", None),
    }
    assert read_experiments(None) == {}
    # a key that needs an adapter not installed here leaves the experiments readable
    policy.write_text(policy.read_text(encoding="utf-8") + "notifiers: [not-installed-here]\n", encoding="utf-8")
    assert list(read_experiments(policy)) == ["seats"]
    policy.write_text("experiments: {seats: {applies_to: task, arms: {solo: {account: a}}}}", encoding="utf-8")
    with pytest.raises(ValueError):
        read_experiments(policy)
    policy.write_text("[not, a, mapping]", encoding="utf-8")
    with pytest.raises(TypeError):
        read_experiments(policy)


def test_a_run_is_live_while_a_process_owns_it(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / WAVE
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text("", encoding="utf-8")

    assert not run_is_live(tmp_path / "runs", WAVE)
    with run_lock(tmp_path / "runs", WAVE):
        assert run_is_live(tmp_path / "runs", WAVE)
    assert not run_is_live(tmp_path / "runs", WAVE)

    (run_dir / "owner.lock").write_text('{"pid": 1}', encoding="utf-8")  # its owner died
    assert not run_is_live(tmp_path / "runs", WAVE)
    with run_lock(tmp_path / "runs", WAVE):  # asking holds nothing
        pass


def test_a_continued_start_whose_log_cannot_be_examined_has_a_log(tmp_path: Path) -> None:
    run_dir = tmp_path / UNIT
    _write(
        run_dir,
        _event("run_started", "00:00", run_id=UNIT, workflow="w", entry="build", only_task="T-1"),
        _start("gate", "00:01", node_type="exec"),
        _event("run_started", "00:02", run_id=UNIT, workflow="w", entry="build", only_task="T-1", resumed=True),
        _start("gate", "00:03", node_type="exec"),
    )
    (run_dir / "logs").symlink_to("logs")

    (attempt,) = read_run(tmp_path, UNIT).attempts

    assert attempt.has_log
