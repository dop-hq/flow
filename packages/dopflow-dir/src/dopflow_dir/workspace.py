"""Plain-directory WorkspaceProvider (no git): for quickstarts and non-git directories."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from dopflow.plugin import LaneRelease, Workspace


@dataclass(frozen=True)
class DirState:
    lane: str
    path: Path
    exists: bool


class DirWorkspaceProvider:
    """Every lane works in `<root>/<lane>` (or in `root` itself when `shared=True`). Keeping and snapshots are no-ops;
    a directory has no HEAD, so its workspaces carry no `base_ref` (no commit), only `base_name`."""

    name = "dir"
    contract_version = "4.11"  # dopflow.plugin contract this adapter is built against

    def __init__(self, root: Path, *, shared: bool = True) -> None:
        self.root = root.resolve()
        self.shared = shared

    @classmethod
    def from_repo(cls, repo: Path) -> DirWorkspaceProvider:
        """Every lane shares `repo`."""
        return cls(repo, shared=True)

    def lane_path(self, lane: str) -> Path:
        return self.root if self.shared else self.root / lane

    def acquire(self, lane: str, base_ref: str) -> Workspace:
        path = self.lane_path(lane)
        path.mkdir(parents=True, exist_ok=True)
        return Workspace(lane=lane, path=path, base_name=base_ref, base_dir=self.root)

    def acquire_branch(self, branch: str, base_ref: str) -> Workspace:
        ws = self.acquire(f"branch-{branch}", base_ref)
        return ws.model_copy(update={"branch": branch})

    def describe(self, lane: str, base_ref: str | None = None) -> DirState:
        path = self.lane_path(lane)
        return DirState(lane=lane, path=path, exists=path.exists())

    def keep(self, ws: Workspace, label: str) -> list[str]:
        return []

    def reset(self, ws: Workspace, base_ref: str, label: str) -> list[str]:
        return []

    def snapshot(self, ws: Workspace, label: str) -> str | None:
        return None

    def head(self, ws: Workspace) -> str | None:
        return None

    def release(self, ws: Workspace) -> LaneRelease:
        return LaneRelease(released=False, reason=f"the {self.name} workspace provider keeps its directories")
