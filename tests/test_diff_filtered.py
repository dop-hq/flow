"""`dop diff` and `diff_stats` in a repository with a clean/smudge filter, such as that of Git LFS or git-crypt."""

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from git_traps import Traps
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.plugin import Workspace
from dopflow.schema import WorkflowSpec
from dopflow_git_worktree.workspace import GitWorktreeProvider

RUN = "20261201-1000-aaaa"
ROT13 = "tr a-zA-Z n-za-mN-ZA-M"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _touch(path: Path, seconds: int = 5) -> None:
    """Another mtime, the content as it is."""
    at = path.stat().st_mtime_ns + seconds * 1_000_000_000
    os.utime(path, ns=(at, at))


class Filtered:
    """A repository whose `*.sec` files a filter stores encrypted, with a lane of its base."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "repo"
        self.runs = tmp_path / "runs"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        _git(self.root, "config", "user.email", "t@example.com")
        _git(self.root, "config", "user.name", "t")
        _git(self.root, "config", "filter.x.clean", ROT13)
        _git(self.root, "config", "filter.x.smudge", ROT13)
        _git(self.root, "config", "filter.x.required", "true")
        (self.root / ".gitattributes").write_text("*.sec filter=x\n")
        (self.root / "t.sec").write_text("untouched secret\n")
        (self.root / "src.py").write_text("one\n")
        (self.root / "tests").mkdir()
        for n in range(20):
            (self.root / "tests" / f"t{n}.sec").write_text(f"test secret {n}\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "base")
        self.base = _git(self.root, "rev-parse", "HEAD")
        self.provider = GitWorktreeProvider(self.root)
        self.ws: Workspace = self.provider.acquire("lane-T-1", "main")
        self.lane = self.ws.path

    def stats(self) -> list[tuple[str, int, int]] | None:
        return self.provider.diff_stats(self.ws)

    def diff(self) -> str:
        start = (
            f'{{"ts": "2026-12-01T10:00:00.000000Z", "event": "run_started", "run_id": "{RUN}", "workflow": "w",'
            f' "entry": "build", "only_task": "T-1", "base_commit": "{self.base}", "base_name": "main"}}\n'
        )
        (self.runs / RUN).mkdir(parents=True, exist_ok=True)
        (self.runs / RUN / "events.jsonl").write_text(start)
        result = CliRunner().invoke(app, ["diff", RUN, "--runs-dir", str(self.runs), "--repo", str(self.root)])
        assert result.exit_code == 0, result.output
        return str(result.output)

    def objects(self) -> set[str]:
        return {str(p.relative_to(self.root)) for p in (self.root / ".git" / "objects").rglob("*") if p.is_file()}


@pytest.fixture
def filtered(tmp_path: Path) -> Filtered:
    return Filtered(tmp_path)


@pytest.mark.parametrize("filtering", [True, False], ids=["filter", "no filter"])
def test_diff_stats_write_no_object_into_the_repository(filtered: Filtered, filtering: bool) -> None:
    if not filtering:
        for name in ("clean", "smudge", "required"):
            _git(filtered.root, "config", "--unset", f"filter.x.{name}")
    (filtered.lane / "new.sec").write_text("new secret\n")
    (filtered.lane / "new.txt").write_text("fresh\n")
    (filtered.lane / "src.py").write_text("two\n")
    (filtered.lane / "t.sec").write_text("an edited secret, longer\n")
    before = filtered.objects()

    stats = filtered.stats()

    assert stats is not None and "new.txt" in [path for path, _, _ in stats]
    assert filtered.objects() == before


@pytest.mark.parametrize("how", ["racy", "mtime"])
def test_an_untouched_filtered_file_is_no_change(filtered: Filtered, how: str) -> None:
    (filtered.lane / "src.py").write_text("two\n")
    if how == "mtime":
        for path in [filtered.lane / "t.sec", *(filtered.lane / "tests").iterdir()]:
            _touch(path)
    else:
        index = Path(_git(filtered.lane, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        os.utime(index, ns=((filtered.lane / "t.sec").stat().st_mtime_ns,) * 2)  # every entry is racy

    stats = filtered.stats()
    out = filtered.diff()

    assert stats == [("src.py", 1, 1)]
    assert "**Files** 1 · +1 −1" in out
    listed = out.split("Filtered, not compared")[0]
    assert ".sec" not in listed
    # git can tell nothing about a file with another mtime without its filter: named, and no change
    assert ("Filtered, not compared" in out and "`t.sec`" in out) == (how == "mtime")


def test_a_filtered_file_git_cannot_compare_is_named_and_counts_no_lines(filtered: Filtered) -> None:
    (filtered.lane / "t.sec").write_text("an edited secret, longer\n")
    (filtered.lane / "tests" / "new.sec").write_text("new secret\nwith two lines\n")
    (filtered.lane / "tests" / "t1.sec").write_text("TEST secret 1\n")  # same size
    _touch(filtered.lane / "tests" / "t1.sec")

    stats = filtered.stats()
    out = filtered.diff()

    assert stats == [("t.sec", 0, 0), ("tests/new.sec", 0, 0)]
    assert "- `t.sec` filtered, not compared" in out
    assert "- `tests/new.sec` filtered, not compared" in out
    assert "- `tests/t1.sec`" in out.split("Filtered, not compared")[-1]
    assert "**Files** 2 · +0 −0" in out
    for text in ("edited secret", "new secret", "TEST secret", "rqvgrq"):
        assert text not in out


def test_a_change_of_the_mode_alone_of_a_filtered_file_counts(filtered: Filtered) -> None:
    (filtered.lane / "t.sec").chmod(0o755)

    assert filtered.stats() == [("t.sec", 0, 0)]


def test_a_deleted_filtered_file_is_a_change(filtered: Filtered) -> None:
    (filtered.lane / "t.sec").unlink()
    (filtered.lane / "tests" / "t1.sec").unlink()
    (filtered.lane / "tests" / "t2.sec").unlink()
    (filtered.lane / "tests" / "t2.sec").symlink_to("../src.py")

    stats = filtered.stats()

    assert stats is not None
    assert [path for path, _, _ in stats] == ["t.sec", "tests/t1.sec", "tests/t2.sec"]


def test_a_folder_replaced_by_a_link_deletes_its_filtered_files(filtered: Filtered, tmp_path: Path) -> None:
    (filtered.lane / "tests").rename(tmp_path / "moved")
    (filtered.lane / "tests").symlink_to(tmp_path / "moved")

    stats = filtered.stats()

    assert stats is not None and {"tests/t0.sec", "tests/t19.sec"} <= {path for path, _, _ in stats}


def test_committed_filtered_files_compare_as_stored(filtered: Filtered) -> None:
    (filtered.lane / "t.sec").write_text("an edited secret, longer\n")
    (filtered.lane / "new.sec").write_text("new secret\n")
    _git(filtered.lane, "add", "-A")
    _git(filtered.lane, "commit", "-qm", "work")
    (filtered.lane / "tests" / "t1.sec").write_text("staged secret, longer\n")
    _git(filtered.lane, "add", "-A")

    stats = filtered.stats()
    out = filtered.diff()

    # a new one counts no lines
    assert stats == [("new.sec", 0, 0), ("t.sec", 1, 1), ("tests/t1.sec", 1, 1)]
    assert "- `new.sec` filtered, not compared" in out
    assert "- `t.sec` +1 −1" in out
    assert "secret" not in out  # the patch holds the stored forms


def test_a_committed_filtered_file_with_another_mtime_keeps_its_change_and_no_lines(filtered: Filtered) -> None:
    (filtered.lane / "t.sec").write_text("an edited secret, longer\n")
    _git(filtered.lane, "commit", "-qam", "work")
    _touch(filtered.lane / "t.sec")

    assert filtered.stats() == [("t.sec", 0, 0)]
    assert "- `t.sec` filtered, not compared" in filtered.diff()


@pytest.mark.parametrize("entry", ["no stat data", "intent to add"])
def test_an_index_entry_without_stat_data_tells_nothing(filtered: Filtered, entry: str) -> None:
    if entry == "no stat data":
        _git(filtered.lane, "read-tree", "HEAD")
        expected: list[tuple[str, int, int]] = []
    else:
        (filtered.lane / "new.sec").write_text("new secret\n")
        _git(filtered.lane, "add", "-N", "new.sec")
        expected = [("new.sec", 0, 0)]
    before = filtered.objects()

    assert filtered.stats() == expected
    assert "new secret" not in filtered.diff()
    assert filtered.objects() == before


def test_a_conflicted_filtered_file_is_a_change_not_compared(filtered: Filtered) -> None:
    for where, text in ((filtered.lane, "lane secret\n"), (filtered.root, "main secret, longer\n")):
        (where / "t.sec").write_text(text)
        _git(where, "commit", "-qam", "edit")
    merge = subprocess.run(["git", "merge", "-q", "main"], cwd=filtered.lane, capture_output=True, check=False)
    assert merge.returncode != 0
    before = filtered.objects()

    stats = filtered.stats()

    assert stats is not None and ("t.sec", 0, 0) in stats
    assert filtered.objects() == before


@pytest.mark.parametrize("where", ["shared config", "global config"])
def test_reading_a_lane_with_filtered_files_starts_no_program(
    filtered: Filtered, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    traps = Traps(tmp_path / "traps", filtered.root)
    (filtered.lane / "new.sec").write_text("new secret\n")
    (filtered.lane / "t.sec").write_text("an edited secret, longer\n")
    _touch(filtered.lane / "tests" / "t1.sec")
    if where == "global config":
        config = tmp_path / "gitconfig"
        config.write_text("")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        for name in ("clean", "smudge", "required"):
            _git(filtered.root, "config", "--unset", f"filter.x.{name}")
    at = ["--global"] if where == "global config" else []
    for name in ("clean", "smudge", "process"):
        _git(filtered.root, "config", *at, f"filter.x.{name}", traps.program(name, passes=True))
    _git(filtered.root, "config", "core.fsmonitor", traps.program("fsmonitor"))
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-index-change").write_text(Path(traps.program("hook")).read_text())
    (hooks / "post-index-change").chmod(0o755)
    _git(filtered.root, "config", "core.hooksPath", str(hooks))

    stats: Any = filtered.stats()
    out = filtered.diff()

    assert traps.ran() == []
    assert stats == [("new.sec", 0, 0), ("t.sec", 0, 0)]
    assert "`tests/t1.sec`" in out


@pytest.mark.parametrize("name", ["x=y", "a.b"])
def test_a_filter_of_any_name_and_a_path_of_any_bytes(filtered: Filtered, name: str) -> None:
    _git(filtered.root, "config", f"filter.{name}.clean", ROT13)
    (filtered.lane / ".git-info").mkdir()
    info = filtered.root / ".git" / "info" / "attributes"
    info.write_text(f"*.odd filter={name}\n")
    odd = os.fsdecode(b":(top) *?\xe9.odd")
    (filtered.lane / odd).write_text("odd secret\n")
    (filtered.lane / "-n.odd").write_text("odd secret\n")

    stats = filtered.stats()

    assert stats is not None and [(added, deleted) for _, added, deleted in stats] == [(0, 0), (0, 0)]
    assert "odd secret" not in filtered.diff()


def test_a_link_with_a_filtered_name_is_compared_as_any_link(filtered: Filtered) -> None:
    (filtered.lane / "link.sec").symlink_to("src.py")
    _git(filtered.lane, "add", "link.sec")
    (filtered.lane / "other.sec").symlink_to("src.py")

    assert filtered.stats() == [("link.sec", 1, 0), ("other.sec", 1, 0)]
    assert "not compared" not in filtered.diff().lower()


def test_a_landed_commit_shows_filtered_files_as_stored(filtered: Filtered) -> None:
    """git may read a checked-out file in place of the object its index entry names."""
    (filtered.root / "t.sec").write_text("landed secret, longer\n")
    (filtered.root / "new.sec").write_text("landed new secret\n")
    _git(filtered.root, "add", "-A")
    _git(filtered.root, "commit", "-qm", "landed")
    later = (filtered.root / "t.sec").stat().st_mtime_ns + 5_000_000_000
    os.utime(filtered.root / ".git" / "index", ns=(later, later))  # no entry is racy

    diff = filtered.provider.commit_diff(_git(filtered.root, "rev-parse", "HEAD"))

    assert diff is not None and "ynaqrq" in diff.patch  # the stored form
    assert "secret" not in diff.patch


def test_a_folder_replaced_by_a_new_filtered_file_loses_its_files(filtered: Filtered) -> None:
    (filtered.root / "d.sec").mkdir()
    (filtered.root / "d.sec" / "plain.txt").write_text("kept\n")
    _git(filtered.root, "add", "-A")
    _git(filtered.root, "commit", "-qm", "folder")
    ws = filtered.provider.acquire("lane-2", "main")
    (ws.path / "d.sec" / "plain.txt").unlink()
    (ws.path / "d.sec").rmdir()
    (ws.path / "d.sec").write_text("new secret\n")

    assert filtered.provider.diff_stats(ws) == [("d.sec", 0, 0), ("d.sec/plain.txt", 0, 1)]


@pytest.mark.parametrize("other", ["plain folder", "folder with a .git", "folder in the lane"])
def test_a_moved_work_tree_keeps_the_lanes_filters(filtered: Filtered, tmp_path: Path, other: str) -> None:
    """The work tree `core.worktree` names holds no `.git` of the lane, so git has to be told both."""
    at = filtered.lane / "other" if other == "folder in the lane" else tmp_path / "other"
    at.mkdir()
    if other == "folder with a .git":
        _git(at, "init", "-q")
    (filtered.root / ".git" / "info" / "attributes").write_text("*.key filter=x\n")  # in no work tree
    _git(filtered.root, "config", "extensions.worktreeConfig", "true")
    _git(filtered.lane, "config", "--worktree", "core.worktree", str(at))
    (at / "new.sec").write_text("new secret\n")
    (at / "t.sec").write_text("an edited secret, longer\n")
    (at / "new.key").write_text("new key\n")
    before = filtered.objects()

    stats = filtered.stats()
    out = filtered.diff()

    assert stats is not None
    assert {("new.key", 0, 0), ("new.sec", 0, 0), ("t.sec", 0, 0)} <= set(stats)
    assert "- `new.sec` filtered, not compared" in out and "- `t.sec` filtered, not compared" in out
    assert "- `new.key` filtered, not compared" in out
    assert not any(text in out for text in ("new secret", "edited secret", "new key"))
    assert filtered.objects() == before


def test_a_new_filtered_file_in_a_new_folder_is_filtered(filtered: Filtered) -> None:
    (filtered.root / ".git" / "info" / "attributes").write_text("secrets/** filter=x\n")
    new = ["newdir/n.sec", "tests/deep/n.sec", "secrets/deep/n", "own/n.txt"]
    for name in new:
        (filtered.lane / name).parent.mkdir(parents=True, exist_ok=True)
        (filtered.lane / name).write_text("new secret\n")
    (filtered.lane / "own" / ".gitattributes").write_text("*.txt filter=x\n")
    before = filtered.objects()

    stats = filtered.stats()
    out = filtered.diff()

    assert stats == [("newdir/n.sec", 0, 0), ("own/.gitattributes", 1, 0), ("own/n.txt", 0, 0),
                     ("secrets/deep/n", 0, 0), ("tests/deep/n.sec", 0, 0)]
    for name in new:
        assert f"- `{name}` filtered, not compared" in out
    assert "new secret" not in out
    assert filtered.objects() == before


def test_a_filter_the_repository_switches_off_is_none(
    filtered: Filtered, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last value of a setting wins in git: an empty one over the global config's program."""
    config = tmp_path / "gitconfig"
    config.write_text(f'[filter "x"]\n\tclean = {ROT13}\n\tsmudge = {ROT13}\n\trequired = true\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    for name in ("clean", "smudge"):
        _git(filtered.root, "config", f"filter.x.{name}", "")
    _git(filtered.root, "config", "filter.x.required", "false")
    (filtered.root / "plain.sec").write_text("one\n")
    _git(filtered.root, "add", "plain.sec")
    _git(filtered.root, "commit", "-qm", "plain")
    ws = filtered.provider.acquire("lane-2", "main")
    (ws.path / "plain.sec").write_text("two\nthree\n")
    (ws.path / "n.sec").write_text("new\n")

    assert filtered.provider.diff_stats(ws) == [("n.sec", 1, 0), ("plain.sec", 2, 1)]


def test_an_ignored_filtered_file_intended_to_be_added_costs_no_figure(filtered: Filtered) -> None:
    (filtered.lane / ".gitignore").write_text("ign/\n")
    (filtered.lane / "ign").mkdir()
    (filtered.lane / "ign" / "n.sec").write_text("new secret\n")
    (filtered.lane / "src.py").write_text("two\n")
    _git(filtered.lane, "add", "-N", "-f", "ign/n.sec")

    stats = filtered.stats()
    out = filtered.diff()

    assert stats == [(".gitignore", 1, 0), ("ign/n.sec", 0, 0), ("src.py", 1, 1)]
    assert "could not be read" not in out and "new secret" not in out


def test_a_restored_lane_names_the_filtered_files_it_cannot_compare(filtered: Filtered) -> None:
    """A restore leaves the index without stat data, so git can tell nothing about a filtered file."""
    (filtered.lane / "tests" / "t1.sec").write_text("an edited secret, longer\n")
    (filtered.lane / "tests" / "t2.sec").unlink()
    (filtered.lane / "new.sec").write_text("new secret\n")
    (filtered.lane / "src.py").write_text("two\n")
    snapshot = filtered.provider.snapshot(filtered.ws, "run/start")
    assert snapshot is not None

    filtered.provider.restore(filtered.ws, snapshot, "lane-T-1")

    assert filtered.stats() == [("new.sec", 0, 0), ("src.py", 1, 1), ("tests/t2.sec", 0, 1)]
    out = filtered.diff()
    unknown = out.split("Filtered, not compared:")[1]
    assert "- `t.sec`" in unknown and "- `tests/t1.sec`" in unknown
    assert "edited secret" not in out


@pytest.mark.parametrize("how", ["permissions", "hard link"])
def test_a_change_of_the_ctime_alone_is_none(filtered: Filtered, tmp_path: Path, how: str) -> None:
    time.sleep(0.05)  # past the tick the checkout wrote its files in
    for n, path in enumerate([filtered.lane / "t.sec", *(filtered.lane / "tests").iterdir()]):
        if how == "permissions":
            path.chmod(0o600)
        else:
            os.link(path, tmp_path / f"link{n}")

    assert filtered.stats() == []
    assert "not compared" not in filtered.diff().lower()


def test_another_file_of_the_same_size_and_mtime_is_named(filtered: Filtered) -> None:
    """git writes many files within one tick, so two of them can share size and mtime."""
    one, two = filtered.lane / "tests" / "t1.sec", filtered.lane / "tests" / "t2.sec"
    at = one.stat().st_mtime_ns
    two.rename(one)
    os.utime(one, ns=(at, at))

    assert "`tests/t1.sec`" in filtered.diff()


@pytest.mark.parametrize("state", ["staged", "committed"])
def test_a_link_in_place_of_a_new_filtered_file_is_compared_as_any_link(filtered: Filtered, state: str) -> None:
    (filtered.lane / "new.sec").write_text("new secret\n")
    _git(filtered.lane, "add", "new.sec")
    if state == "committed":
        _git(filtered.lane, "commit", "-qm", "add")
    (filtered.lane / "new.sec").unlink()
    (filtered.lane / "new.sec").symlink_to("src.py")

    assert filtered.stats() == [("new.sec", 1, 0)]
    out = filtered.diff()
    assert "- `new.sec` +1 −0" in out and "not compared" not in out.lower()


def test_a_change_git_recorded_in_the_index_counts(filtered: Filtered) -> None:
    """git sets the size of a racy entry to 0 once its filter showed that the file differs."""
    _git(filtered.root, "config", "core.trustctime", "false")  # or git takes a later second as the change
    time.sleep(1.1)
    secret = filtered.lane / "t.sec"
    index = Path(_git(filtered.lane, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    at = secret.stat().st_mtime_ns
    secret.write_text("UNTOUCHED SECRET\n")  # the size as it was
    os.utime(secret, ns=(at, at))
    os.utime(index, ns=(at, at))
    assert _git(filtered.lane, "status", "--porcelain") == "M t.sec"

    assert filtered.stats() == [("t.sec", 0, 0)]
    assert "- `t.sec` filtered, not compared" in filtered.diff().split("Filtered, not compared:")[0]


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_file_git_is_told_to_overlook_is_no_change(filtered: Filtered, flag: str) -> None:
    _git(filtered.lane, "update-index", flag, "src.py", "t.sec", "tests/t1.sec")
    (filtered.lane / "src.py").write_text("two\nthree\n")
    (filtered.lane / "t.sec").write_text("an edited secret, longer\n")
    (filtered.lane / "tests" / "t1.sec").unlink()
    assert _git(filtered.lane, "status", "--porcelain") == ""

    assert filtered.stats() == []
    out = filtered.diff()
    assert "No change." in out and "not compared" not in out.lower()


@pytest.mark.parametrize(("word", "attribute"), [("unspecified", ""), ("unset", "*.txt -filter\n"), ("set", "*.txt filter\n")])
def test_a_filter_named_as_git_words_an_attribute_without_one(filtered: Filtered, word: str, attribute: str) -> None:
    """`git check-attr` prints these words for a path that selects no filter as well."""
    (filtered.lane / "t.odd").write_text("old\n")
    _git(filtered.lane, "add", "t.odd")
    _git(filtered.lane, "commit", "-qm", "odd")
    (filtered.lane / "t.odd").write_text("odd secret, edited\n")
    _git(filtered.root, "config", f"filter.{word}.clean", ROT13)
    (filtered.root / ".git" / "info" / "attributes").write_text(f"{attribute}*.odd filter={word}\n")
    (filtered.lane / "new").mkdir()
    (filtered.lane / "new" / "plain.txt").write_text("plain\n")
    (filtered.lane / "src.py").write_text("two\n")
    (filtered.lane / "new" / "n.odd").write_text("odd secret\n")

    assert filtered.stats() == [("new/n.odd", 0, 0), ("new/plain.txt", 1, 0), ("src.py", 1, 1), ("t.odd", 0, 0)]
    out = filtered.diff()
    assert "- `new/n.odd` filtered, not compared" in out and "- `new/plain.txt` +1 −0" in out
    assert "- `t.odd` filtered, not compared" in out
    assert "odd secret" not in out


@pytest.mark.parametrize(("edit", "runs"), [("true", False), ("touch t.sec tests/*.sec", False), ("echo two > src.py", True)])
def test_a_step_on_a_changed_lane_skips_an_untouched_one(filtered: Filtered, tmp_path: Path, edit: str, runs: bool) -> None:
    ran = tmp_path / "ran"
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "work": {"type": "exec", "cmd": edit},
                "review": {"type": "exec", "cmd": f"echo ran > {ran}"},
            },
            "flows": {"build": [{"use": "work"}, {"use": "review", "when": "diff.files != 0"}]},
        }
    )
    engine = StepEngine(wf, runs_dir=filtered.runs, workspace=GitWorktreeProvider(filtered.root), tasks=None)

    asyncio.run(engine.run(only_task="TASK-1"))

    assert ran.exists() is runs
