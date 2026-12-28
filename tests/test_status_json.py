"""`dop status --json`: the scheduler, else the latest run, as one JSON object; and the yard-tui example over it."""

import asyncio
import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from test_scheduler import Sessions, _engine, _policy, _tasks, _workflow
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.protocols import SessionRequest
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler

STATUS_KEYS = {
    "workflow",
    "live",
    "started_at",
    "updated_at",
    "stopped_at",
    "stop_reason",
    "units",
    "waiting",
    "accounts",
    "rows",
    "summary",
}
UNIT_KEYS = {"id", "title", "status", "lane", "run_id", "current_node", "error"}
UNIT_KEYS |= {"account", "harness", "model", "effort"}
YARD_TUI = Path(__file__).resolve().parent.parent / "examples" / "yard-tui.toml"


def _status(runs_dir: Path) -> dict[str, Any]:
    res = CliRunner().invoke(app, ["status", "--json", "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output
    return json.loads(res.output)


def _scheduler_run(tmp_path: Path, runs_dir: Path) -> dict[str, Any]:
    """Runs a scheduler over T-1 (titled) and T-3 (waits for T-1); returns `dop status --json` taken mid-run."""
    tasks = _tasks(
        tmp_path / "tasks.yaml", {"id": "T-1", "title": "First task"}, {"id": "T-3", "dependencies": ["T-1"]}
    )
    sessions = Sessions()
    seen: dict[str, Any] = {}

    async def look(req: SessionRequest) -> None:
        if "live" not in seen:
            seen["live"] = _status(runs_dir)

    sessions.hooks["T-1"] = look
    engine = _engine(_workflow(concurrency=2), tmp_path, tasks, sessions, router=PolicyRouter(_policy(max_concurrent=2)))
    engine.runs_dir = runs_dir
    asyncio.run(Scheduler(engine, tasks=tasks).run())
    return seen["live"]


def test_status_json_prints_the_live_scheduler(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    live = _scheduler_run(tmp_path, runs_dir)
    assert set(live) == STATUS_KEYS | {"slots"}  # the session holds a slot of its capped account
    [slot] = live["slots"]
    assert (slot["kind"], slot["name"], slot["in_use"]) == ("account", "acct", 1)
    assert [h["task_id"] for h in slot["holders"]] == ["T-1"]
    assert live["live"] is True and live["workflow"] == "sched-demo"
    assert live["started_at"] and live["updated_at"] and live["stopped_at"] is None and live["stop_reason"] is None
    assert [set(u) for u in live["units"]] == [UNIT_KEYS]
    unit = live["units"][0]
    run_id = next(p.name for p in runs_dir.iterdir() if (p / "events.jsonl").is_file())
    assert unit == {
        "id": "T-1",
        "title": "First task",
        "status": "running",
        "lane": "lane-T-1",
        "run_id": run_id,
        "current_node": "build/impl",
        "error": None,
        "account": "acct",
        "harness": "claude",
        "model": "opus",
        "effort": None,
    }
    assert [w["id"] for w in live["waiting"]] == ["T-3"] and "T-1" in live["waiting"][0]["reason"]
    assert live["waiting"][0].keys() == {"id", "title", "reason"}
    assert [a["name"] for a in live["accounts"]] == ["acct"]


def test_status_json_without_a_scheduler_prints_the_latest_run(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _scheduler_run(tmp_path, runs_dir)
    data = _status(runs_dir)
    assert set(data) == STATUS_KEYS
    assert data["live"] is False and data["workflow"] == "sched-demo"
    assert data["started_at"] and data["updated_at"] and data["stopped_at"]
    assert data["waiting"] == [] and data["accounts"] == []
    [unit] = data["units"]
    assert set(unit) == UNIT_KEYS
    assert unit == {
        "id": "T-1",
        "title": "First task",
        "status": "completed",
        "lane": "lane-T-1",
        "run_id": unit["run_id"],
        "current_node": "build/commit",
        "error": None,
        "account": None,
        "harness": None,
        "model": None,
        "effort": None,
    }
    assert (runs_dir / unit["run_id"] / "events.jsonl").is_file()


def test_status_json_with_no_runs_prints_the_empty_shape(tmp_path: Path) -> None:
    data = _status(tmp_path / "runs")
    assert data == {
        "workflow": None,
        "live": False,
        "started_at": None,
        "updated_at": None,
        "stopped_at": None,
        "stop_reason": None,
        "units": [],
        "waiting": [],
        "accounts": [],
        "rows": [],
        "summary": ["no runs"],
    }


def test_status_json_prints_once_on_a_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from rich.console import Console

    from dopflow import cli

    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    state = {"pid": os.getpid(), "workflow": "w", "started_at": "2026-12-09T10:00:00Z", "stopped_at": None, "units": {}}
    (runs_dir / "scheduler.json").write_text(json.dumps(state), encoding="utf-8")

    def no_sleep(s: float) -> None:
        raise AssertionError("dop status --json redraws")

    monkeypatch.setattr(cli, "console", Console(force_terminal=True, width=120))
    monkeypatch.setattr(cli.time, "sleep", no_sleep)
    cli.status(runs_dir=runs_dir, as_json=True)
    out = capsys.readouterr().out
    assert "\x1b[" not in out
    data = json.loads(out)
    assert data["live"] is True and data["workflow"] == "w" and data["units"] == []


def _rows(data: Any, path: str) -> list[dict[str, Any]]:
    for part in path.split("."):
        data = data[part]
    assert isinstance(data, list)
    return data


_FIELD_KEYS = ("field", "since", "until")


def _fields(view: dict[str, Any]) -> set[str]:
    """Every row field the view names: its columns, its id, its tone and what its detail reads."""
    fields = {f for c in view["columns"] for f in ([c] if isinstance(c, str) else [c[k] for k in _FIELD_KEYS if k in c])}
    fields |= {view["id"], *([view["tone"]] if "tone" in view else [])}
    detail = view.get("detail", {})
    for panel in (detail, detail.get("also", {}), detail.get("side", {})):
        fields |= {panel["field"]} if "field" in panel else set()
        fields.update(re.findall(r"\{(\w+)\}", " ".join(panel.get("command", []))))
    return fields


def test_status_json_context_returns_stages_and_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs_dir = tmp_path / "runs"
    _scheduler_run(tmp_path, runs_dir)
    cache_dir = tmp_path / "burst-cache"
    cache_dir.mkdir()
    (cache_dir / "policy-state.json").write_text(json.dumps({"profile": "balanced"}), encoding="utf-8")
    monkeypatch.setenv("DOP_BURST_CACHE_DIR", str(cache_dir))

    res = CliRunner().invoke(app, ["status", "--json", "--context", "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert set(data) == {"stages", "next"}
    assert isinstance(data["stages"], list) and len(data["stages"]) == 4
    assert all({"name", "state"} <= set(s) for s in data["stages"])
    assert "idle:" in data["next"]
    assert "load " in data["next"]


def test_yard_tui_example_views_match_the_json_dop_prints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = YARD_TUI.read_text(encoding="utf-8")
    manifest = tomllib.loads(text)
    # relative to the manifest: the project root, from examples/ and from a copy in .dopflow/
    assert manifest["yard-tui"]["cwd"] == ".."
    assert "dopflow" in manifest["yard-tui"]["title"]
    views = {v["title"]: v for v in manifest["views"]}
    assert set(views) == {"Wave", "Waiting", "Accounts", "Runs", "Sessions"}
    wave = views["Wave"]
    assert wave["source"] == {"stream": ["dop", "status", "--json", "--watch"], "rows": "rows"}
    assert (wave["summary"], wave["tone"], wave["detail"]["field"]) == ("summary", "tone", "detail")
    assert (wave["detail"]["side"]["key"], wave["detail"]["side"]["field"]) == ("m", "accounts")
    assert views["Waiting"]["source"] == {"command": ["dop", "status", "--json"], "rows": "waiting"}
    assert views["Accounts"]["source"] == {"command": ["dop", "status", "--json"], "rows": "accounts"}
    assert views["Runs"]["source"]["command"][:4] == ["dop", "report", "--json", "--since"]
    assert views["Sessions"]["source"]["command"][:4] == ["dop", "session", "list", "--json"]

    # the commands run in the manifest's cwd, the project root, with the default runs directory
    runs_dir = tmp_path / ".dopflow" / "runs"
    live = _scheduler_run(tmp_path, runs_dir)
    monkeypatch.chdir(tmp_path)

    def run(command: list[str]) -> Any:
        assert command[0] == "dop"
        res = CliRunner().invoke(app, command[1:])
        assert res.exit_code == 0, res.output
        return json.loads(res.output)

    # a stream prints the same document as the command without `--watch`
    outputs = {
        title: run([a for a in view["source"].get("command") or view["source"]["stream"] if a != "--watch"])
        for title, view in views.items()
    }
    if "context" in manifest:
        ctx_out = run(manifest["context"]["command"])
        assert "stages" in ctx_out and "next" in ctx_out
    # Waiting and Accounts hold rows while the scheduler is live; Wave and Runs hold rows
    # both live and after the run finishes.
    for title, view in views.items():
        datasets = [live] if title in {"Waiting", "Accounts"} else [outputs[title]]
        if title == "Wave":
            datasets.append(live)
        for data in datasets:
            rows = _rows(data, view["source"]["rows"])
            assert rows, title
            for row in rows:
                assert _fields(view) <= set(row), (title, _fields(view) - set(row))
                if "command" in (detail := view.get("detail", {})):
                    cmd = [re.sub(r"\{(\w+)\}", lambda m, r=row: str(r[m.group(1)]), a) for a in detail["command"]]
                    res = CliRunner().invoke(app, cmd[1:])
                    assert res.exit_code == 0, res.output
