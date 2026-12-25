import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, IntakeRefused, StepEngine
from dopflow.protocols import Task, Workspace
from dopflow.rules import BuiltinRules, IntakeConfig, Rules, Unit, UnitConfig, select_tasks
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider

# ------------------------------------------------------------------ intake (AC #2, #3)


def test_default_intake_admits_ready_and_names_the_reason_otherwise() -> None:
    rules = BuiltinRules()
    assert rules.intake(Task(id="A", title="a", status="ready")) is None
    assert rules.intake(Task(id="B", title="b", status="todo")) == "status todo, intake takes ready"


def test_intake_can_require_labels_and_other_statuses() -> None:
    rules = BuiltinRules(intake=IntakeConfig(status=["ready", "todo"], labels=["auto"]))
    admitted, skipped = select_tasks(
        [
            Task(id="A", title="a", status="todo", labels=["auto"]),
            Task(id="B", title="b", status="ready"),
            Task(id="C", title="c", status="done", labels=["auto"]),
        ],
        rules,
    )
    assert [t.id for t in admitted] == ["A"]
    assert [(t.id, r) for t, r in skipped] == [("B", "lacks label auto"), ("C", "status done, intake takes ready, todo")]


def test_intake_exclude_labels_skips_matching_tasks_and_combines_with_labels() -> None:
    assert IntakeConfig().exclude_labels == []
    rules = BuiltinRules(intake=IntakeConfig(labels=["auto"], exclude_labels=["host", "wip"]))
    admitted, skipped = select_tasks(
        [
            Task(id="A", title="a", status="ready", labels=["auto"]),
            Task(id="B", title="b", status="ready", labels=["auto", "host"]),
            Task(id="C", title="c", status="ready", labels=["auto", "host", "wip"]),
            Task(id="D", title="d", status="ready", labels=["host"]),
        ],
        rules,
    )
    assert [t.id for t in admitted] == ["A"]
    assert [(t.id, r) for t, r in skipped] == [
        ("B", "has excluded label host"),
        ("C", "has excluded label host, wip"),
        ("D", "lacks label auto"),
    ]


def test_plan_and_fresh_run_skip_tasks_with_excluded_label(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        "name: t\nintake:\n  exclude_labels: [host]\n"
        "modules:\n  gate:\n    type: exec\n    cmd: 'true'\n"
        "flows:\n  build:\n    - use: gate\n",
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n"
        "  - id: TASK-1\n    title: host task\n    status: ready\n    labels: [host]\n"
        "  - id: TASK-2\n    title: normal task\n    status: ready\n",
        encoding="utf-8",
    )

    plan = CliRunner().invoke(
        app,
        ["plan", str(wf_file), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")],
        env={"COLUMNS": "200"},
    )
    assert plan.exit_code == 0, plan.output
    assert "Planned task: TASK-2" in plan.output
    assert "TASK-1: has excluded label host" in plan.output

    run = CliRunner().invoke(
        app,
        ["run", str(wf_file), "--only", "TASK-1", "--tasks", str(tasks_file), "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs")],
        env={"COLUMNS": "200"},
    )
    assert run.exit_code == 1
    assert "TASK-1 not admitted by intake: has excluded label host" in run.output
    assert not (tmp_path / "runs").exists()


def test_repo_dopflow_yaml_takes_its_own_tasks_and_excludes_host_label() -> None:
    from dopflow.schema import load_workflow

    wf = load_workflow(Path("dopflow.yaml"))
    assert wf.intake.exclude_labels == ["host"]
    rules = wf.rules()
    own = "repo:dopflow"
    assert rules.intake(Task(id="T-1", title="normal", status="ready", labels=[own])) is None
    other = Task(id="T-2", title="another repo", status="ready", labels=["repo:other"])
    assert rules.intake(other) == f"lacks label {own}"
    assert rules.intake(Task(id="T-3", title="host only", status="ready", labels=[own, "host"])) == "has excluded label host"
    assert f"--label {own}" in wf.modules["collect-prs"].cmd


def _yaml_workflow(tmp_path: Path, statuses: dict[str, str]) -> tuple[Path, Path]:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        "name: t\nmodules:\n  gate:\n    type: exec\n    cmd: 'true'\nflows:\n  build:\n    - use: gate\n",
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        "tasks:\n" + "".join(f"  - id: {t}\n    title: {t}\n    status: {s}\n" for t, s in statuses.items()),
        encoding="utf-8",
    )
    return wf_file, tasks_file


def test_plan_selects_an_admitted_task_and_says_why_others_are_skipped(tmp_path: Path) -> None:
    wf_file, tasks_file = _yaml_workflow(tmp_path, {"TASK-1": "todo", "TASK-2": "in_progress", "TASK-3": "ready"})
    res = CliRunner().invoke(
        app,
        ["plan", str(wf_file), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    assert "Planned task: TASK-3" in res.output
    assert "TASK-1: status todo, intake takes ready" in res.output
    assert "TASK-2: status in_progress, intake takes ready" in res.output


def test_fresh_run_of_a_task_the_intake_refuses_stops_before_a_lane(tmp_path: Path) -> None:
    wf_file, tasks_file = _yaml_workflow(tmp_path, {"TASK-1": "todo"})
    res = CliRunner().invoke(
        app,
        ["run", str(wf_file), "--only", "TASK-1", "--tasks", str(tasks_file), "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs")],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 1
    assert "TASK-1 not admitted by intake: status todo, intake takes ready" in res.output
    assert "change the task on the board so the intake admits it" in res.output
    assert not (tmp_path / "runs").exists()
    assert "status: todo" in tasks_file.read_text(encoding="utf-8")


class _Workspaces:
    name = "fake"

    def __init__(self, path: Path) -> None:
        self.path = path
        self.acquired: list[str] = []

    def acquire(self, lane: str, base_ref: str) -> Workspace:
        self.acquired.append(lane)
        return Workspace(lane=lane, path=self.path, base_ref=base_ref)

    def keep(self, ws: Workspace, label: str) -> list[str]:
        return []

    def reset(self, ws: Workspace, base_ref: str, label: str) -> list[str]:
        return []

    def snapshot(self, ws: Workspace, label: str) -> str | None:
        return None


def test_resumed_run_of_a_claimed_task_is_not_checked_by_intake(tmp_path: Path) -> None:
    wf_file, _ = _yaml_workflow(tmp_path, {"TASK-1": "ready"})
    from dopflow.schema import load_workflow

    wf = load_workflow(wf_file)
    tasks = FakeTaskProvider([{"id": "TASK-1", "title": "TASK-1", "status": "ready"}])
    workspaces = _Workspaces(tmp_path)
    crash = True

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if crash:
            raise KeyboardInterrupt
        return ExecResult(0)

    engine = StepEngine(wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=workspaces, exec_runner=exec_runner)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(engine.run(only_task="TASK-1"))
    assert tasks.get_task("TASK-1").status == "in_progress"  # claimed: the intake no longer admits it

    crash = False
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.resumed and outcome.ok
    assert workspaces.acquired == ["lane-TASK-1", "lane-TASK-1"]

    # a fresh run of the same task now stops before acquiring a lane
    with pytest.raises(IntakeRefused, match="status in_review"):
        asyncio.run(engine.run(only_task="TASK-1"))
    assert workspaces.acquired == ["lane-TASK-1", "lane-TASK-1"]


class _AdmitAll:
    """A `Rules` implementation other than the built-in one, as a rule language would supply."""

    def canonical_status(self, board_status, labels, status_map):  # type: ignore[no-untyped-def]
        return "ready"

    def intake(self, task: Task) -> str | None:
        return None

    def units(self, tasks: Sequence[Task]) -> list[Unit]:
        return [Unit(id="all", tasks=[t.id for t in tasks])]

    def start(
        self,
        task: Task,
        board: Sequence[Task],
        running: Sequence[Task],
        *,
        provider: object | None = None,
        would_start: object | None = None,
    ) -> str | None:
        return None


def test_engine_takes_any_rules_implementation(tmp_path: Path) -> None:
    rules: Rules = _AdmitAll()

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    engine = StepEngine(
        WorkflowSpec.model_validate({"name": "t", "modules": {"g": {"type": "exec", "cmd": "true"}},
                                     "flows": {"build": [{"use": "g"}]}}),
        runs_dir=tmp_path / "runs",
        tasks=FakeTaskProvider([{"id": "TASK-1", "title": "TASK-1", "status": "done"}]),
        workspace=_Workspaces(tmp_path),
        exec_runner=exec_runner,
        rules=rules,
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok


# ------------------------------------------------------------------ units (AC #4)


def _tasks() -> list[Task]:
    return [
        Task(id="P-1", title="a", parent_id="P"),
        Task(id="X", title="x", labels=["unit:docs"]),
        Task(id="P-2", title="b", parent_id="P", labels=["unit:docs"]),
        Task(id="Y", title="y"),
    ]


def test_units_default_to_one_task_each() -> None:
    assert BuiltinRules().units(_tasks()) == [
        Unit(id="P-1", tasks=["P-1"]),
        Unit(id="X", tasks=["X"]),
        Unit(id="P-2", tasks=["P-2"]),
        Unit(id="Y", tasks=["Y"]),
    ]


def test_units_group_by_parent_task() -> None:
    assert BuiltinRules(units=UnitConfig(by="parent")).units(_tasks()) == [
        Unit(id="P", tasks=["P-1", "P-2"]),
        Unit(id="X", tasks=["X"]),
        Unit(id="Y", tasks=["Y"]),
    ]


def test_units_group_by_label() -> None:
    assert BuiltinRules(units=UnitConfig(by="label", label_prefix="unit:")).units(_tasks()) == [
        Unit(id="P-1", tasks=["P-1"]),
        Unit(id="unit:docs", tasks=["X", "P-2"]),
        Unit(id="Y", tasks=["Y"]),
    ]


def test_units_by_label_need_a_prefix_and_load_from_the_workflow() -> None:
    with pytest.raises(ValidationError, match="label_prefix"):
        UnitConfig(by="label")
    wf = WorkflowSpec.model_validate(
        {"name": "t", "units": {"by": "parent"}, "intake": {"labels": ["auto"]},
         "modules": {"g": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "g"}]}}
    )
    rules = wf.rules()
    assert rules.unit_config.by == "parent"
    assert rules.intake(Task(id="A", title="a")) == "lacks label auto"
