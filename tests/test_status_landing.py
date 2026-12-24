"""`dop status --json` while two units of a wave are done with their steps and only one can land."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from test_wave import Execs, FakeHarness, _data, _engine, _tasks, _wave

from dopflow.engine import ExecResult
from dopflow.schema import WorkflowSpec
from dopflow.status_rows import status_document

pytestmark = pytest.mark.usefixtures("pool_order")


def _rows(runs: Path, later: float = 0) -> dict[str, dict[str, Any]]:
    return {r["id"]: r for r in status_document(runs, now=time.time() + later)["rows"]}


def test_a_unit_that_waits_for_another_to_land_says_so(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    seen: dict[str, Any] = {}

    class Land(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> ExecResult:
            if cmd.startswith("merge") and not seen:
                end = time.monotonic() + 60
                while not all(r["step"] in {"commit ✓", "merge"} for r in _rows(runs, 60).values()):
                    assert time.monotonic() < end, "timed out waiting for both at the landing"
                    await asyncio.sleep(0.01)
                seen.update(soon=_rows(runs), late=_rows(runs, 60))
            return await super().__call__(cmd, cwd, env, **kw)

    tasks = _tasks(tmp_path / "t.yaml", {"id": "T-1"}, {"id": "T-2"})
    outcome = _wave(_engine(WorkflowSpec.model_validate(_data()), tmp_path, tasks, FakeHarness(), Land()))
    assert outcome.ok, outcome.error
    lands = next(r for r in seen["late"].values() if r["step"] == "merge")
    waits = next(r for r in seen["late"].values() if r["step"] == "commit ✓")
    assert waits["status"] == "running" and f"until {lands['id']} has landed" in waits["note"] and waits["runner"] is None
    assert waits["note"] in str(waits["detail"]) and "landed" not in (lands["note"] or "")
    assert seen["soon"][waits["id"]]["note"] is None  # a gap of a moment is no wait
