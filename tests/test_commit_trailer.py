"""The commit modules of dopflow.yaml commit through scripts/commit.sh: one trailer line
`Dopflow: <task id> | <run id> | <joke>`, the joke one line of the script's list, picked by the task id."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

from dopflow.engine import render_template

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "commit.sh"

PLAIN = "Keep the task id\n\nThe body says what changed."
TRAILED = PLAIN + "\n\nCo-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"


def _cmd(module: str, message: str) -> str:
    mods = yaml.safe_load((REPO / "dopflow.yaml").read_text(encoding="utf-8"))["modules"]
    ctx = {
        "commit": {"message": message},
        "task": {"id": "TASK-0065", "title": message.splitlines()[0]},
        "run": {"id": "20261210-1924-1462"},
    }
    cmd = render_template(mods[module]["cmd"], ctx, quote=shlex.quote)
    return cmd.replace("scripts/commit.sh", shlex.quote(str(SCRIPT)))  # the test repo has no scripts/


def _run(repo: Path, cmd: str) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for key, val in [("user.name", "t"), ("user.email", "t@t")]:
        subprocess.run(["git", "-C", str(repo), "config", key, val], check=True)
    (repo / "f.txt").write_text("change\n")
    subprocess.run(["/bin/sh", "-c", cmd], cwd=repo, check=True)


def _log(repo: Path, fmt: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "log", "-1", f"--format={fmt}"],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("message", [PLAIN, TRAILED], ids=["plain", "ends-with-trailer"])
def test_commit_with_message_adds_task_trailer(tmp_path: Path, message: str) -> None:
    repo = tmp_path / "repo"
    _run(repo, _cmd("commit-with-message", message))
    task, run, joke = _dopflow(repo)
    assert (task, run) == ("TASK-0065", "20261210-1924-1462")
    assert joke in _lines()
    trailers = _log(repo, "%(trailers)")
    if message is TRAILED:
        assert "Co-Authored-By: Claude Sonnet 5.5" in trailers
    assert _log(repo, "%s") == "Keep the task id"
    assert _log(repo, "%B").count("TASK-0065") == 1
    tracked = subprocess.run(["git", "-C", str(repo), "ls-files"], check=True, capture_output=True, text=True)
    assert tracked.stdout.split() == ["f.txt"]


def test_plain_commit_adds_task_trailer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _run(repo, _cmd("commit", "Keep the task id"))
    assert _dopflow(repo)[:2] == ["TASK-0065", "20261210-1924-1462"]
    assert _log(repo, "%(trailers:only,unfold)").count("\n") == 0  # one trailer line
    assert _log(repo, "%s") == "Keep the task id"


def _dopflow(repo: Path) -> list[str]:
    """The fields of the commit's `Dopflow:` trailer."""
    return _log(repo, "%(trailers:key=Dopflow,valueonly)").split(" | ")


def _lines() -> list[str]:
    """The trailer lines of the script's list."""
    text = SCRIPT.read_text(encoding="utf-8")
    return re.findall(r"^  '([^']+)' \\?$", text, flags=re.MULTILINE)


def test_the_list_holds_trailer_lines() -> None:
    lines = _lines()
    assert len(lines) >= 10
    assert all(re.fullmatch(r"\S+ [A-Z][A-Za-z-]*: \S.*", line) for line in lines)  # an emoji, then a joke


def test_one_task_always_gets_the_same_line_and_tasks_spread(tmp_path: Path) -> None:
    def line_of(task: str, n: int) -> str:
        repo = tmp_path / f"repo-{task}-{n}"
        _run(repo, _cmd("commit", "Keep the task id").replace("TASK-0065", task))
        return _dopflow(repo)[2]

    assert line_of("TASK-0065", 1) == line_of("TASK-0065", 2)
    assert len({line_of(f"TASK-{n:04d}", 0) for n in range(8)}) > 1


def test_commit_message_prompt_asks_for_unwrapped_paragraphs() -> None:
    text = (REPO / "prompts" / "commit-message.md").read_text(encoding="utf-8")
    assert "Wrap body lines" not in text
    assert "one line, without hard line breaks" in text


def test_commit_message_prompt_asks_for_no_trailers() -> None:
    text = (REPO / "prompts" / "commit-message.md").read_text(encoding="utf-8")
    assert "no trailer lines" in text and "Co-Authored-By" in text


def _gate_cmd(check: str) -> str:
    """The shipped `gate` module's command with its test commands replaced by `check`, run by plain
    `sh`: the host's `dop-burst` branch is cut out, a test never reads the host's scheduler."""
    cmd = yaml.safe_load((REPO / "dopflow.yaml").read_text(encoding="utf-8"))["modules"]["gate"]["cmd"]
    head, rest = cmd.split("gate='", 1)
    tail = rest.split("';", 1)[1]
    assert "dop-burst" in tail
    return (head + f"gate={shlex.quote(check)}; exec sh -c \"$gate\"").replace(
        "scripts/intent-to-add.sh", str(REPO / "scripts" / "intent-to-add.sh")
    )


def _git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for key, val in [("user.name", "t"), ("user.email", "t@t")]:
        subprocess.run(["git", "-C", str(repo), "config", key, val], check=True)
    (repo / ".gitignore").write_text("ignored.txt\n")
    (repo / "old.txt").write_text("fine\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)


def test_gate_marks_the_files_the_commit_holds_and_not_ignored_ones(tmp_path: Path) -> None:
    _git_repo(tmp_path)
    (tmp_path / "new.txt").write_text("new\n")
    (tmp_path / "ignored.txt").write_text("ignored\n")
    check = "git ls-files > seen.txt"
    subprocess.run(["/bin/sh", "-c", _gate_cmd(check)], cwd=tmp_path, check=True)
    seen = (tmp_path / "seen.txt").read_text().split()
    assert "new.txt" in seen and "ignored.txt" not in seen
    subprocess.run(["sh", str(SCRIPT), "TASK-1", "run", "msg"], cwd=tmp_path, check=True)
    committed = _log(tmp_path, "%H")
    files = subprocess.run(["git", "-C", str(tmp_path), "ls-tree", "-r", "--name-only", committed],
                           check=True, capture_output=True, text=True).stdout.split()
    assert "new.txt" in files and "ignored.txt" not in files


def test_gate_rejects_a_new_file_a_git_grep_check_rejects(tmp_path: Path) -> None:
    """The wave-16 case: the file is untracked while build/gate runs, tracked at land/gate."""
    _git_repo(tmp_path)
    (tmp_path / "new.txt").write_text("forbidden\n")
    check = "! git grep -q forbidden"
    gate = subprocess.run(["/bin/sh", "-c", _gate_cmd(check)], check=False, cwd=tmp_path)
    assert gate.returncode != 0
    # the failure comes from the check seeing the new file: without it the same check passes
    (tmp_path / "new.txt").unlink()
    subprocess.run(["/bin/sh", "-c", _gate_cmd(check)], check=True, cwd=tmp_path)
