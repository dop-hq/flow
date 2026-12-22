"""Unit tests for `DirWorkspaceProvider`."""

from __future__ import annotations

from pathlib import Path

from dopflow_dir.workspace import DirWorkspaceProvider


def test_dir_provider_shared_and_per_lane_paths_and_release(tmp_path: Path) -> None:
    shared = DirWorkspaceProvider.from_repo(tmp_path / "repo")
    ws_shared = shared.acquire("lane-1", "main")
    assert ws_shared.path == (tmp_path / "repo").resolve()
    assert shared.describe("lane-1").exists is True
    assert shared.release(ws_shared).released is False
    assert shared.release(ws_shared).reason == "the dir workspace provider keeps its directories"

    per_lane = DirWorkspaceProvider(tmp_path / "lanes", shared=False)
    assert per_lane.describe("lane-a").exists is False
    ws_a = per_lane.acquire("lane-a", "main")
    assert ws_a.path == (tmp_path / "lanes" / "lane-a").resolve()
    assert per_lane.describe("lane-a").exists is True
    assert per_lane.keep(ws_a, "k") == []
    assert per_lane.reset(ws_a, "main", "r") == []
    assert per_lane.snapshot(ws_a, "s") is None
    assert per_lane.head(ws_a) is None
    rel = per_lane.release(ws_a)
    assert rel.released is False and ws_a.path.is_dir()
