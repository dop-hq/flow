"""`dop report --json` lists a task's recorded outputs, the arms it runs in and the size of its commit.

An output declared with `record: true` is a measurement: the report lists the task's latest value of
it under `records`, and null while the task never delivered it. A declared output `experiment.<name>`
is the task's arm in experiment `<name>`, beside the arms policy.yaml assigns. The size of a commit is
journaled when the commit is made, since a later rebase replaces that commit.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.journal import (
    CommitSize,
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
)
from dopflow.report import build_report, render_report
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

runner = CliRunner()
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"

# delivers `plan.files` 1 on its first attempt and 2 on its second
MEASURE = (
    "n=$(cat count 2>/dev/null || echo 0); n=$((n+1)); echo $n > count; "
    """printf '{"plan.files": %s, "experiment.plan": "reviewed"}\\n' "$n\""""
)


def _workflow(**measure: Any) -> dict[str, Any]:
    return {
        "name": "t",
        "modules": {
            "measure": {
                "type": "exec",
                "cmd": MEASURE,
                "outputs": [
                    {"name": "plan.files", "record": True},
                    "experiment.plan",
                    {"name": "plan.words", "optional": True, "record": True},
                ],
                **measure,
            },
        },
        "flows": {"build": [{"use": "measure", "id": "first"}, {"use": "measure", "id": "second"}]},
    }


# ------------------------------------------------------------------ declaring


def test_an_output_entry_takes_record() -> None:
    wf = WorkflowSpec.model_validate(_workflow())
    assert wf.modules["measure"].recorded_outputs == ["plan.files", "plan.words"]
    assert wf.modules["measure"].outputs == ["plan.files", "experiment.plan", "plan.words"]
    assert wf.recorded_outputs == ["plan.files", "plan.words"]
    assert wf.experiment_outputs == ["plan"]


def test_record_takes_only_a_boolean() -> None:
    data = _workflow()
    data["modules"]["measure"]["outputs"][0] = {"name": "plan.files", "record": "often"}
    with pytest.raises(ValidationError, match="record"):
        WorkflowSpec.model_validate(data)


def test_dop_validate_accepts_record(tmp_path: Path) -> None:
    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(_workflow()), encoding="utf-8")
    res = runner.invoke(app, ["validate", str(path)], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    # the report reads a recorded output and an arm: neither is an output nothing reads
    assert "reads it" not in res.output


def test_a_policy_experiment_of_the_same_name_is_a_validation_error(tmp_path: Path) -> None:
    policy = yaml.safe_load((EXAMPLES / "policy.yaml").read_text(encoding="utf-8"))
    [name] = list(policy["experiments"])[:1]
    data = _workflow()
    data["modules"]["measure"]["outputs"][1] = f"experiment.{name}"
    wf, pol = tmp_path / "workflow.yaml", tmp_path / "policy.yaml"
    wf.write_text(yaml.safe_dump(data), encoding="utf-8")
    pol.write_text(yaml.safe_dump(policy), encoding="utf-8")
    res = runner.invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    assert f"experiment '{name}' is both a policy.yaml experiment" in res.output
    data["modules"]["measure"]["outputs"][1] = "experiment.plan"
    wf.write_text(yaml.safe_dump(data), encoding="utf-8")
    res = runner.invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "300"})
    assert "is both a policy.yaml experiment" not in res.output


# ------------------------------------------------------------------ reporting


def _run(tmp_path: Path) -> Path:
    wf = WorkflowSpec.model_validate(_workflow())
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path / "ws"))
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome
    return outcome.events_path.parent


def test_the_report_lists_the_latest_recorded_value_and_an_undelivered_one_as_null(tmp_path: Path) -> None:
    run_dir = _run(tmp_path)
    started = json.loads((run_dir / "events.jsonl").read_text().splitlines()[0])
    assert started["recorded_outputs"] == ["plan.files", "plan.words"]
    res = runner.invoke(app, ["report", run_dir.name, "--runs-dir", str(run_dir.parent), "--json"])
    assert res.exit_code == 0, res.output
    [task] = json.loads(res.output)["tasks"]
    # delivered twice: the second delivery counts
    assert task["records"] == {"plan.files": 2, "plan.words": None}
    assert task["experiments"] == {"plan": "reviewed"}
    text = render_report(build_report(EventJournal(run_dir)))
    assert "records: plan.files=2, plan.words=—" in text
    assert "experiments: plan=reviewed" in text


def _journal(tmp_path: Path, *, recorded: list[str] | None = None) -> EventJournal:
    j = EventJournal(tmp_path / "runs" / "r1")
    j.append(RunStartedEvent(run_id="r1", workflow="wf", entry="build", only_task="T-1", recorded_outputs=recorded))
    return j


def test_a_task_in_two_experiments_lists_both(tmp_path: Path) -> None:
    j = _journal(tmp_path)
    # policy.yaml assigned the account arm, the workflow picked the plan arm itself
    j.append(NodeStartedEvent(node_id="pick", flow="build", step_id="pick", node_type="exec", task_id="T-1"))
    j.append(NodeCompletedEvent(node_id="pick", task_id="T-1", outputs={"experiment.plan": "as-written"}))
    j.append(NodeStartedEvent(node_id="implement", flow="build", step_id="implement", node_type="agent",
                              task_id="T-1", harness="claude", account="a", experiment="seats", arm="solo"))
    j.append(NodeCompletedEvent(node_id="implement", task_id="T-1"))
    j.append(RunCompletedEvent(run_id="r1", ok=True))
    [task] = build_report(j)["tasks"]
    assert task["experiments"] == {"plan": "as-written", "seats": "solo"}


def test_the_commit_size_is_the_one_journaled_when_the_commit_was_made(tmp_path: Path) -> None:
    j = _journal(tmp_path)
    j.append(NodeStartedEvent(node_id="commit", flow="build", step_id="commit", module="commit",
                              node_type="exec", task_id="T-1", head="a" * 40))
    j.append(NodeCompletedEvent(node_id="commit", task_id="T-1", head="b" * 40,
                                commit_size=CommitSize(files=2, added=30, deleted=4)))
    j.append(RunCompletedEvent(run_id="r1", ok=True))
    [task] = build_report(j)["tasks"]
    # no repo: git cannot read the commit, the journal still knows its size
    assert task["commit"]["sha"] == "b" * 40
    assert task["commit"]["size"] == {"files": 2, "added": 30, "deleted": 4}
    assert "· 2 files +30 -4" in render_report(build_report(j))


def test_a_journal_without_these_fields_still_reads(tmp_path: Path) -> None:
    j = _journal(tmp_path)
    j.append(NodeStartedEvent(node_id="commit", flow="build", step_id="commit", module="commit",
                              node_type="exec", task_id="T-1"))
    j.append(NodeCompletedEvent(node_id="commit", task_id="T-1", head="b" * 40))
    j.append(RunCompletedEvent(run_id="r1", ok=True))
    [task] = build_report(j)["tasks"]
    assert task["records"] == {} and task["experiments"] == {}
    assert task["commit"]["size"] is None
    text = render_report(build_report(j))
    assert "records:" not in text and "experiments:" not in text and "files +" not in text


def test_a_provider_with_commit_stats_journals_the_size_and_one_without_leaves_it_out(tmp_path: Path) -> None:
    def stats(ws: Any, since: str, head: str) -> list[tuple[str, int, int]] | None:
        assert (since, head) == ("h0", "h1")
        return [("a.py", 10, 2), ("b.png", 0, 0)]

    wf = WorkflowSpec.model_validate(
        {"name": "t", "modules": {"commit": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "commit"}]}}
    )
    for name, provider_stats in (("with", stats), ("without", None)):
        heads = iter(["h0", "h1", "h1", "h1"])
        ws = FakeWorkspaceProvider(
            tmp_path / name / "ws", head_fn=lambda _ws, h=heads: next(h), commit_stats=provider_stats
        )
        outcome = asyncio.run(StepEngine(wf, runs_dir=tmp_path / name / "runs", workspace=ws).run(only_task="T-1"))
        done = next(e for e in map(json.loads, outcome.events_path.read_text().splitlines())
                    if e["event"] == "node_completed")
        assert done["head"] == "h1"
        if provider_stats is None:
            assert "commit_size" not in done
        else:
            assert done["commit_size"] == {"files": 2, "added": 10, "deleted": 2}
