"""Read-only nodes in a disposable checkout (policy.yaml `enforcement.read_only: disposable-checkout`)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow import plugins
from dopflow.cli import app
from dopflow.engine import StepEngine, build_plan
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

ACCOUNTS = {"main": {"harness": "claude"}}
FINDINGS = [{"file": "a.py", "line": 1, "severity": "low", "body": "x"}]

PREPARE = "echo base > base.txt && echo committed > committed.txt && mkdir -p new && echo fresh > new/untracked.txt"
SCRIBBLE = "echo scribbled >> base.txt && echo scribbled > committed.txt && echo x > stray.txt && rm new/untracked.txt"


def _workflow(review: dict[str, Any]) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "prepare": {"type": "exec", "cmd": PREPARE},
                "review": {"access": "read-only", **review},
            },
            "flows": {"build": [{"use": "prepare"}, {"use": "review"}]},
        }
    )


def _engine(
    tmp_path: Path, review: dict[str, Any], act: Any = None, *, read_only: str = "disposable-checkout"
) -> tuple[StepEngine, FakeWorkspaceProvider]:
    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            return act(req)

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    ws = FakeWorkspaceProvider(tmp_path / "lanes", shared=False, copies=True)
    engine = StepEngine(
        _workflow(review),
        runs_dir=tmp_path / "runs",
        workspace=ws,
        harness_factory=lambda name: Harness(),
        read_only=read_only,
    )
    return engine, ws


def _events(engine: StepEngine) -> tuple[list[dict[str, Any]], Path]:
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    events = [json.loads(line) for line in outcome.events_path.read_text().splitlines()]
    return events, outcome.events_path


def _review_end(events: list[dict[str, Any]]) -> dict[str, Any]:
    return next(
        e for e in events if e["event"] in ("node_completed", "node_failed") and e["node_id"].endswith("/review")
    )


def test_an_exec_node_writes_into_the_copy_and_delivers_its_outputs(tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    review = {
        "type": "exec",
        "cmd": f"pwd > {seen} && cat base.txt > {seen}.base && {SCRIBBLE} && "
        f"echo '```json' && echo '{{\"review.verdict\": \"ok\"}}' && echo '```'",
        "outputs": ["review.verdict"],
    }
    engine, ws = _engine(tmp_path, review)
    events, _ = _events(engine)
    lane = ws.lane_path("lane-TASK-1")

    end = _review_end(events)
    assert end["event"] == "node_completed", end
    assert end["outputs"] == {"review.verdict": "ok"}
    started = next(e for e in events if e["event"] == "node_started" and e["node_id"].endswith("/review"))
    assert started["checkout"] == "disposable"

    copy = Path(seen.read_text().strip())
    assert copy != lane
    assert not copy.exists()
    assert ws.copies_removed == ws.copies_made and len(ws.copies_made) == 1
    assert (lane / "base.txt").read_text() == "base\n"
    assert (lane / "committed.txt").read_text() == "committed\n"
    assert (lane / "new" / "untracked.txt").read_text() == "fresh\n"
    assert not (lane / "stray.txt").exists()
    assert Path(f"{seen}.base").read_text() == "base\n"


def test_an_agent_node_delivers_through_the_output_dir_and_its_writes_stay_out(tmp_path: Path) -> None:
    cwds: list[Path] = []

    def act(req: SessionRequest) -> SessionResult:
        cwds.append(req.cwd)
        subprocess.run(["/bin/sh", "-c", SCRIBBLE], cwd=req.cwd, check=True)
        out = Path(req.env["DOP_OUTPUT_DIR"]) / "review.findings.json"
        out.write_text(json.dumps(FINDINGS), encoding="utf-8")
        return SessionResult(ok=True, session_id="s", text="done")

    engine, ws = _engine(tmp_path, {"type": "agent", "prompt": "review", "outputs": ["review.findings"]}, act)
    events, _ = _events(engine)
    lane = ws.lane_path("lane-TASK-1")

    end = _review_end(events)
    assert end["event"] == "node_completed", end
    assert end["outputs"]["review.findings"][0]["body"] == "x"
    assert cwds[0] != lane and not cwds[0].exists()
    assert not (lane / "stray.txt").exists()
    assert (lane / "base.txt").read_text() == "base\n"
    assert (lane / "new" / "untracked.txt").read_text() == "fresh\n"


def test_the_copy_is_removed_after_a_failed_attempt(tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    engine, ws = _engine(tmp_path, {"type": "exec", "cmd": f"pwd > {seen} && {SCRIBBLE} && exit 3"})
    events, _ = _events(engine)
    assert _review_end(events)["event"] == "node_failed"
    assert not Path(seen.read_text().strip()).exists()
    assert ws.copies_removed == ws.copies_made
    assert not (ws.lane_path("lane-TASK-1") / "stray.txt").exists()


def test_the_copy_is_removed_when_the_session_raises(tmp_path: Path) -> None:
    cwds: list[Path] = []

    def act(req: SessionRequest) -> SessionResult:
        cwds.append(req.cwd)
        raise RuntimeError("runner crashed")

    engine, ws = _engine(tmp_path, {"type": "agent", "prompt": "review"}, act)
    with pytest.raises(RuntimeError):
        _events(engine)
    assert cwds and not cwds[0].exists()
    assert ws.copies_removed == ws.copies_made


def test_without_the_option_a_read_only_node_runs_in_the_lane(tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    engine, ws = _engine(tmp_path, {"type": "exec", "cmd": f"pwd > {seen}"}, read_only="lane")
    events, _ = _events(engine)
    assert Path(seen.read_text().strip()) == ws.lane_path("lane-TASK-1")
    started = next(e for e in events if e["event"] == "node_started" and e["node_id"].endswith("/review"))
    assert started.get("checkout") is None


def test_a_workspace_without_copies_fails_the_node(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {"review": {"type": "exec", "cmd": "echo x > out.txt", "access": "read-only"}},
            "flows": {"build": [{"use": "review"}]},
        }
    )
    root = tmp_path / "ws"
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(root), read_only="disposable-checkout"
    )
    events, _ = _events(engine)
    end = _review_end(events)
    assert end["event"] == "node_failed"
    assert "disposable-checkout" in end["error"]
    assert not (root / "out.txt").exists()


# ------------------------------------------------------------------ policy and plan


def test_the_option_defaults_to_the_lane() -> None:
    assert PolicySpec.model_validate({"accounts": ACCOUNTS}).enforcement.read_only == "lane"
    pol = PolicySpec.model_validate({"accounts": ACCOUNTS, "enforcement": {"read_only": "disposable-checkout"}})
    assert pol.enforcement.read_only == "disposable-checkout"


def test_build_plan_marks_read_only_nodes_disposable(tmp_path: Path) -> None:
    ws = FakeWorkspaceProvider(tmp_path / "ws", copies=True)
    steps = {
        s.step_id: s.enforcement
        for s in build_plan(_workflow({"type": "exec", "cmd": "true"}), workspace=ws, read_only="disposable-checkout").steps
    }
    assert steps == {"prepare": "not enforced", "review": "disposable checkout"}
    plain = build_plan(_workflow({"type": "exec", "cmd": "true"}), workspace=ws).steps
    assert {s.enforcement for s in plain} == {"not enforced"}


@pytest.mark.parametrize("workspace", ["fake", None])
def test_build_plan_shows_that_a_workspace_without_copies_fails_the_node(
    tmp_path: Path, workspace: str | None
) -> None:
    provider = FakeWorkspaceProvider(tmp_path / "ws", name="fake") if workspace == "fake" else None
    steps = {
        s.step_id: s.enforcement
        for s in build_plan(
            _workflow({"type": "exec", "cmd": "true"}), workspace=provider, read_only="disposable-checkout"
        ).steps
    }
    assert steps["prepare"] == "not enforced"
    assert "disposable checkout unsupported" in steps["review"]
    assert "node fails" in steps["review"]
    assert f"'{workspace or 'none'}'" in steps["review"]


def test_dop_plan_shows_the_option(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        plugins,
        "build_workspace_provider",
        lambda repo, **kw: FakeWorkspaceProvider(repo, name="fake", copies=True),
    )
    monkeypatch.setattr(plugins, "_LOADED", {})
    wf_file = tmp_path / "workflow.yaml"
    wf = _workflow({"type": "exec", "cmd": "true"})
    wf_file.write_text(yaml.safe_dump(wf.model_dump(mode="json", exclude_none=True)), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(
        yaml.safe_dump({"accounts": ACCOUNTS, "enforcement": {"read_only": "disposable-checkout"}}),
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        app,
        ["plan", str(wf_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r"), "--policy", str(pol_file)],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert "read_only=disposable-checkout" in res.output
    row = next(line for line in res.output.splitlines() if " review " in line)
    assert "read-only: disposable checkout" in row


@pytest.mark.parametrize("kind", ["exec", "agent"])
def test_the_diff_figures_of_a_node_in_a_copy_are_those_of_the_lane(tmp_path: Path, kind: str) -> None:
    """A copy need not tell what the lane tells: its index lacks the stat data of the lane's."""
    seen = tmp_path / "seen"

    def act(req: SessionRequest) -> SessionResult:
        seen.write_text(req.prompt.split()[-1], encoding="utf-8")
        return SessionResult(ok=True, session_id="s", text="done")

    review = (
        {"type": "exec", "cmd": f"echo {{{{diff.files}}}} > {seen}"}
        if kind == "exec"
        else {"type": "agent", "prompt": "files {{diff.files}}"}
    )
    engine, ws = _engine(tmp_path, review, act)
    ws.diff_stats = lambda at: [("a.py", 1, 0)] if at.path == ws.lane_path("lane-TASK-1") else []
    events, _ = _events(engine)

    assert _review_end(events)["event"] == "node_completed"
    assert seen.read_text(encoding="utf-8").strip() == "1"
