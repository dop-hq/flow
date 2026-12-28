"""`dop diff`: what a run's lane has changed, and the commit a landed run left."""

import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.diff_command import MAX_CHARS, MAX_LINES

ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = [ROOT / "examples" / "yard-tui.toml", ROOT / "src" / "dopflow" / "starter" / "yard-tui.toml"]
RUN = "20261201-1000-aaaa"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(cwd: Path, name: str, text: str) -> str:
    (cwd / name).write_text(text, encoding="utf-8")
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-qm", f"add {name}")
    return _git(cwd, "rev-parse", "HEAD")


class Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "repo"
        self.runs = tmp_path / "runs"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        _git(self.root, "config", "user.email", "t@example.com")
        _git(self.root, "config", "user.name", "t")
        self.base = _commit(self.root, "base.txt", "one\ntwo\n")
        self.lane = self.root / ".dopflow" / "worktrees" / "lane-T-1"

    def add_lane(self) -> Path:
        _git(self.root, "worktree", "add", "-q", "-b", "dop/lane-T-1", str(self.lane), self.base)
        return self.lane

    def journal(self, *events: dict[str, Any], run_id: str = RUN, ts: str = "2026-12-01T10:00:00.000000Z") -> None:
        start = {
            "event": "run_started", "run_id": run_id, "workflow": "w", "entry": "build", "only_task": "T-1",
            "base_commit": self.base, "base_name": "main",
        }
        directory = self.runs / run_id
        directory.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"ts": ts, **e}) + "\n" for e in (start, *events)]
        (directory / "events.jsonl").write_text("".join(lines), encoding="utf-8")

    def diff(self, run_id: str = RUN) -> Any:
        return CliRunner().invoke(app, ["diff", run_id, "--runs-dir", str(self.runs), "--repo", str(self.root)])


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def _work(lane: Path) -> None:
    """One committed, one uncommitted and one new file."""
    _commit(lane, "committed.txt", "c1\nc2\n")
    (lane / "base.txt").write_text("one\nTWO\n", encoding="utf-8")
    (lane / "new.txt").write_text("fresh\n", encoding="utf-8")


def _landed(sha: str) -> list[dict[str, Any]]:
    return [
        {"event": "node_completed", "node_id": "land/merge", "task_id": "T-1", "duration_ms": 1, "base_head": sha},
        {"event": "run_completed", "run_id": RUN, "ok": True, "landed_tasks": ["T-1"]},
    ]


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    """Every file and directory below `root` with its mtime and size; of an object only the size, as
    git touches one it would have written, so that no gc drops it."""
    return {
        str(p): (0 if "objects" in p.parts else p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")
    }


def test_running_lane_shows_committed_uncommitted_and_new_files(repo: Repo) -> None:
    _work(repo.add_lane())
    repo.journal()

    result = repo.diff()

    assert result.exit_code == 0, result.output
    out = result.output
    assert "- `base.txt` +1 −1" in out
    assert "- `committed.txt` +2 −0" in out
    assert "- `new.txt` +1 −0" in out
    assert out.index("- `new.txt`") < out.index("```diff")
    assert out.count("```diff") == 3
    for line in ("+TWO", "+c2", "+fresh"):
        assert line in out


def test_parked_lane_on_a_moved_base_shows_only_its_own_change(repo: Repo) -> None:
    lane = repo.add_lane()
    _commit(lane, "mine.txt", "mine\n")
    _commit(repo.root, "theirs.txt", "theirs\n")
    _git(lane, "rebase", "-q", "main")
    repo.journal({"event": "run_completed", "run_id": RUN, "ok": False, "park": {"reason": "ask", "kind": "question"}})

    out = repo.diff().output

    assert "`mine.txt`" in out
    assert "theirs" not in out


def test_call_leaves_lane_index_files_and_objects_alone(repo: Repo) -> None:
    lane = repo.add_lane()
    _work(lane)
    (lane / "staged.txt").write_text("staged\n", encoding="utf-8")
    _git(lane, "add", "staged.txt")
    repo.journal()
    before = _tree(lane), _tree(repo.root / ".git")

    assert repo.diff().exit_code == 0

    after = _tree(lane), _tree(repo.root / ".git")
    assert after == before
    assert not list(repo.root.rglob("*.lock"))


def test_call_works_while_the_lane_index_is_locked(repo: Repo) -> None:
    lane = repo.add_lane()
    _work(lane)
    repo.journal()
    index = Path(_git(lane, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    lock = index.with_name("index.lock")
    lock.write_text("held by the agent", encoding="utf-8")

    result = repo.diff()

    assert result.exit_code == 0, result.output
    assert lock.read_text(encoding="utf-8") == "held by the agent"


def test_landed_run_shows_its_landed_commit(repo: Repo) -> None:
    sha = _commit(repo.root, "landed.txt", "done\n")
    repo.journal(*_landed(sha))

    result = repo.diff()

    assert result.exit_code == 0, result.output
    assert sha[:12] in result.output
    assert "add landed.txt" in result.output
    assert "- `landed.txt` +1 −0" in result.output
    assert "+done" in result.output


@pytest.mark.parametrize("sha", [None, "0" * 40])
def test_run_without_lane_and_commit_ends_with_a_message(repo: Repo, sha: str | None) -> None:
    repo.journal(*(_landed(sha) if sha else []))

    result = repo.diff()

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "no lane" in result.output


def test_lane_taken_over_by_a_later_run_is_not_shown(repo: Repo) -> None:
    _work(repo.add_lane())
    repo.journal()
    repo.journal(run_id="20261202-1000-bbbb", ts="2026-12-02T10:00:00.000000Z")

    result = repo.diff()

    assert result.exit_code == 1
    assert "20261202-1000-bbbb" in result.output
    assert "fresh" not in result.output


@pytest.mark.parametrize("run_id", ["nope", "..", "../runs/" + RUN, "/etc"])
def test_run_id_names_a_run_never_a_path(repo: Repo, run_id: str) -> None:
    repo.journal()

    result = repo.diff(run_id)

    assert result.exit_code == 1
    assert "no run" in result.output


def test_text_cannot_end_its_block_or_carry_control_characters(repo: Repo) -> None:
    lane = repo.add_lane()
    text = "```\n````\n# not a heading\n\x1b[31mred\x07\rover\u202e\x9b\n"
    (lane / "a`b.md").write_bytes(text.encode())
    (lane / "latin1.txt").write_bytes(b"caf\xe9\n")
    repo.journal()

    result = repo.diff()

    assert result.exit_code == 0, result.output
    out = result.output
    assert not re.search("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202e]", out)
    assert "- ``a`b.md`` +" in out
    assert "`````diff" in out
    open_fence = ""
    for line in out.splitlines():
        if not open_fence and (mark := re.match(r"(`{3,})diff$", line)):
            open_fence = mark[1]
        elif open_fence and re.match(rf" {{0,3}}{open_fence}`*\s*$", line):
            open_fence = ""
        elif not open_fence:
            assert "not a heading" not in line
    assert not open_fence


def test_binary_file_is_named_without_content(repo: Repo) -> None:
    (repo.add_lane() / "blob.bin").write_bytes(b"\0secretbytes\0")
    repo.journal()

    out = repo.diff().output

    assert "- `blob.bin` binary" in out
    assert "secretbytes" not in out


def test_long_diff_is_cut_and_says_how_much_is_missing(repo: Repo) -> None:
    (repo.add_lane() / "long.txt").write_text("x\n" * (MAX_LINES + 500), encoding="utf-8")
    repo.journal()

    out = repo.diff().output

    assert f"- `long.txt` +{MAX_LINES + 500} −0" in out
    assert len(out.splitlines()) < MAX_LINES + 30
    missing = re.search(r"Cut: (\d+) of (\d+) diff lines are not shown", out)
    assert missing
    assert int(missing[2]) - int(missing[1]) <= MAX_LINES
    assert int(missing[1]) >= 500


def test_diff_of_long_lines_is_cut_at_the_character_limit(repo: Repo) -> None:
    width, count = 5000, 100
    (repo.add_lane() / "wide.txt").write_text(("x" * width + "\n") * count, encoding="utf-8")
    repo.journal()

    out = repo.diff().output

    assert width * count > MAX_CHARS and count < MAX_LINES
    assert len(out) < MAX_CHARS + 2000
    missing = re.search(r"Cut: (\d+) of (\d+) diff lines are not shown", out)
    assert missing
    assert int(missing[1]) >= count - MAX_CHARS // width


@pytest.mark.parametrize("manifest", MANIFESTS, ids=["example", "starter"])
def test_manifest_opens_the_diff_on_capital_d_of_the_unit_view(manifest: Path, tmp_path: Path) -> None:
    data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    unit_view = data["views"][0]
    action = next(a for a in unit_view["actions"] if a["key"] == "D")
    assert action["run"] == ["dop", "diff", "{run_id}"]
    assert action["show"] == "markdown"
    if yard_tui := shutil.which("yard-tui"):
        written = tmp_path / ".dopflow" / "yard-tui.toml"  # as `dop init` places it, its root filled in
        written.parent.mkdir()
        written.write_text(manifest.read_text(encoding="utf-8").replace("@CWD@", ".."), encoding="utf-8")
        check = subprocess.run([yard_tui, "--manifest", str(written), "--check"], check=False, capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr
