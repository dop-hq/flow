"""Shell completion of `dop`: what each option and argument suggests, the four shell protocols, the
installed scripts, and that a tab press stays quiet, read-only and cheap."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
import shellingham
import yaml
from typer.testing import CliRunner

import dopflow.plugins
from dopflow import completion
from dopflow.cli import app
from dopflow.journal import (
    STATE_FILE,
    BoardTransitionEvent,
    EventJournal,
    NodeStartedEvent,
    PoolStartedEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
)
from dopflow.ownership import run_lock

ROOT = Path(__file__).resolve().parent.parent

WAVE_RUN = "20261209-1500-aaaa"
OPEN_RUN = "20261209-1400-bbbb"
DONE_RUN = "20261209-1300-cccc"
CLOSED_RUN = "20261209-1200-dddd"

HOSTILE_TITLE = "Evil $(touch pwned) `touch pwned` \x1b]0;x\x07[/red]\nsecond line"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workflow, a yaml board and a policy in the current directory."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOP_POLICY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workflow: dict[str, Any] = {
        "version": 1,
        "name": "demo",
        "entry": "build",
        "tasks": {"provider": "yaml"},
        "modules": {"build": {"type": "exec", "access": "worktree-write", "cmd": "true"}},
        "flows": {"build": [{"use": "build"}]},
    }
    Path("workflow.yaml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    _board("tasks.yaml", {"id": "T-1", "title": HOSTILE_TITLE}, {"id": "T-2", "title": "Second"})
    policy = {
        "version": 1,
        "accounts": {"main": {"harness": "claude"}, "spare": {"harness": "claude", "opt_in": True}},
        "routes": {"llm": ["main"], "implement:deep": ["spare"]},
    }
    Path("policy.yaml").write_text(yaml.safe_dump(policy), encoding="utf-8")
    return tmp_path


def _board(path: str, *tasks: dict[str, Any]) -> None:
    items = [{"status": "ready", **t} for t in tasks]
    Path(path).write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")


def _journal(runs: Path, run_id: str, *events: Any) -> None:
    journal = EventJournal(runs / run_id)
    journal.run_dir.mkdir(parents=True)
    for event in events:
        journal.append(event)


def _started(run_id: str, task: str | None = None, **kwargs: Any) -> RunStartedEvent:
    return RunStartedEvent(run_id=run_id, workflow="demo", entry="build", only_task=task, **kwargs)


@pytest.fixture
def runs(project: Path) -> Path:
    """A live wave (`T-1` running, `T-2` and the unit `U-3` waiting) and three other runs."""
    runs = project / "runs"
    _journal(
        runs,
        WAVE_RUN,
        _started(WAVE_RUN, wave_units=["T-1", "T-2", "U-3"]),
        PoolStartedEvent(
            node_id="build/lanes", units=["T-1", "T-2", "U-3"], unit_tasks={"U-3": ["T-3", "T-4"]}
        ),
    )
    _journal(runs, OPEN_RUN, _started(OPEN_RUN, "T-7"))
    _journal(runs, DONE_RUN, _started(DONE_RUN, "T-8"), RunCompletedEvent(run_id=DONE_RUN, ok=True))
    _journal(runs, CLOSED_RUN, _started(CLOSED_RUN, "T-9"), RunClosedEvent(run_id=CLOSED_RUN))
    state = {"pid": os.getpid(), "wave": WAVE_RUN, "units": {"T-1": {"status": "running", "run_id": "x"}}}
    (runs / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
    return runs


def _complete(line: str) -> dict[str, str]:
    """`{value: help}` of the candidates at the end of `line`, over the fish protocol."""
    result = CliRunner().invoke(
        app,
        [],
        prog_name="dop",
        env={
            "_DOP_COMPLETE": "complete_fish",
            "_TYPER_COMPLETE_FISH_ACTION": "get-args",
            "_TYPER_COMPLETE_ARGS": line,
        },
    )
    assert result.exit_code == 0, (result.output, result.exception)
    pairs = (row.partition("\t") for row in result.stdout.split("\n") if row)
    return {value: text for value, _, text in pairs}


# ------------------------------------------------------------------ task ids


@pytest.mark.parametrize(
    "line",
    [
        "dop run --only ",
        "dop plan --only ",
        "dop run workflow.yaml --only ",
        "dop move ",
        "dop reset ",
        "dop wave add ",
    ],
)
def test_task_ids_with_titles(project: Path, line: str) -> None:
    found = _complete(line)
    assert list(found) == ["T-1", "T-2"]
    assert found["T-2"] == "Second"


def test_task_ids_filter_by_what_is_typed(project: Path) -> None:
    assert list(_complete("dop run --only T-2")) == ["T-2"]
    assert list(_complete("dop run --only=T-2")) == ["--only=T-2"]


@pytest.mark.parametrize(
    "line",
    [
        "dop run other/flow.yaml --only ",
        "dop run other/flow.yaml --policy policy.yaml --only ",
        "dop move --workflow other/flow.yaml ",
        "dop reset -w other/flow.yaml ",
        "dop wave add --workflow other/flow.yaml ",
    ],
)
def test_task_ids_read_the_typed_workflow(project: Path, line: str) -> None:
    Path("other").mkdir()
    shutil.copy("workflow.yaml", "other/flow.yaml")
    _board("other/tasks.yaml", {"id": "O-1", "title": "Other"})
    assert list(_complete(line)) == ["O-1"]


def test_task_ids_read_the_typed_tasks_file(project: Path) -> None:
    _board("elsewhere.yaml", {"id": "E-1", "title": "Else"})
    assert list(_complete("dop run --tasks elsewhere.yaml --only ")) == ["E-1"]


def test_outside_text_is_stripped_and_unsafe_values_are_dropped(project: Path) -> None:
    _board(
        "tasks.yaml",
        {"id": "T-1", "title": HOSTILE_TITLE},
        {"id": "$(touch pwned)", "title": "id"},
        {"id": "a b", "title": "space"},
        {"id": "-n", "title": "reads as an option"},
        {"id": "T-*", "title": "a glob"},
        {"id": "*", "title": "every file"},
    )
    found = _complete("dop run --only ")
    assert list(found) == ["T-1"]
    assert found["T-1"] == "Evil $(touch pwned) `touch pwned` [/red] second line"


def _backlog_board(root: Path, count: int) -> None:
    """A Backlog.md board of `count` tasks, each the size of a written-out one."""
    tasks = root / "backlog" / "tasks"
    tasks.mkdir(parents=True)
    (root / "backlog" / "config.yml").write_text('task_prefix: "task"\n', encoding="utf-8")
    front = "".join(f"  - 'area:part-{n}'\n" for n in range(30))
    text = "\n".join(f"A line {n} of the description, with `code` and a path." for n in range(30))
    for n in range(1, count + 1):
        (tasks / f"task-{n} - Task-{n}.md").write_text(
            f"---\nid: TASK-{n}\ntitle: Task number {n}\nstatus: To Do\nassignee: []\n"
            f"created_date: '2026-12-01 10:00'\nlabels:\n{front}dependencies:\n  - TASK-1\n"
            f"references:\n{front}priority: medium\n---\n\n## Description\n\n{text}\n",
            encoding="utf-8",
        )


def test_a_backlog_board_of_a_few_hundred_tasks_completes(project: Path) -> None:
    _backlog_board(project / "board", 400)
    workflow = yaml.safe_load(Path("workflow.yaml").read_text(encoding="utf-8"))
    workflow["tasks"] = {"provider": "backlog-md", "options": {"board": "board"}}
    Path("workflow.yaml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    found = _complete("dop run --only ")
    assert len(found) == 400
    assert found["TASK-7"] == "Task number 7"


@pytest.mark.parametrize("name", ["workflow.yaml", "tasks.yaml"])
@pytest.mark.parametrize("content", ["{not: [yaml", "- 1\n", None])
def test_missing_or_invalid_files_give_nothing(project: Path, name: str, content: str | None) -> None:
    Path(name).unlink() if content is None else Path(name).write_text(content, encoding="utf-8")
    assert _complete("dop run --only ") == {}


def test_a_slow_board_gives_nothing_within_the_deadline(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(*args: Any, **kwargs: Any) -> None:
        try:
            time.sleep(30)
        except Exception:  # noqa: BLE001 - as an adapter would; the deadline passes it by
            time.sleep(30)

    monkeypatch.setattr(dopflow.plugins, "build_task_provider", slow)
    monkeypatch.setattr(completion, "DEADLINE_SECONDS", 0.2)
    began = time.monotonic()
    assert _complete("dop run --only ") == {}
    assert time.monotonic() - began < 5


def test_completing_writes_nothing(project: Path, runs: Path) -> None:
    def files() -> dict[str, bytes]:
        return {str(p): p.read_bytes() for p in project.rglob("*") if p.is_file()}

    before = files()
    for line in ("dop run --only ", "dop tail --runs-dir runs ", "dop wave drop --runs-dir runs "):
        assert _complete(line)
    assert files() == before


# ------------------------------------------------------------------ pool units and runs


@pytest.mark.parametrize("command", ["drop", "move"])
def test_waiting_pool_units(runs: Path, command: str) -> None:
    found = _complete(f"dop wave {command} --runs-dir runs ")
    assert list(found) == ["T-2", "U-3"]
    assert "T-3, T-4" in found["U-3"]


def test_no_running_wave_gives_no_units(project: Path) -> None:
    assert _complete("dop wave drop --runs-dir nowhere ") == {}


@pytest.mark.parametrize("line", ["dop tail ", "dop report ", "dop report --since "])
def test_run_ids_with_status_and_task(runs: Path, line: str) -> None:
    command, option = line.split()[1], "--since " if "--since" in line else ""
    found = _complete(f"dop {command} --runs-dir runs {option}")
    assert list(found) == [WAVE_RUN, OPEN_RUN, DONE_RUN, CLOSED_RUN]
    assert found[DONE_RUN] == "completed · demo · T-8"
    assert "wave" in found[WAVE_RUN]


@pytest.mark.parametrize("command", ["tail", "report"])
def test_a_run_in_progress_shows_as_running(runs: Path, command: str) -> None:
    with run_lock(runs, OPEN_RUN):
        found = _complete(f"dop {command} --runs-dir runs ")
    assert found[OPEN_RUN] == "running · demo · T-7"
    assert found[WAVE_RUN] == "running · demo · wave"  # the live scheduler names it
    assert _complete(f"dop {command} --runs-dir runs ")[OPEN_RUN] == "interrupted · demo · T-7"


def test_report_leaves_out_runs_already_named(runs: Path) -> None:
    assert WAVE_RUN not in _complete(f"dop report --runs-dir runs {WAVE_RUN} ")


def _grow(runs: Path, run_id: str, events: int, *, leading: str = "") -> None:
    """Make the journal of `run_id` large, as a long run does, `leading` before its first line."""
    path = runs / run_id / "events.jsonl"
    started, *rest = path.read_text(encoding="utf-8").splitlines(keepends=True)
    step = NodeStartedEvent(node_id="build/build", flow="build", step_id="build", node_type="exec")
    filler = f"{step.model_dump_json()}\n" * events
    path.write_text(leading + started + filler + "".join(rest), encoding="utf-8")


@pytest.mark.parametrize("command", ["tail", "close"])
def test_a_large_journal_on_the_newest_run_hides_no_run(runs: Path, command: str) -> None:
    _grow(runs, WAVE_RUN, 60_000)
    # a unit run journals its board transition before it journals its start
    moved = BoardTransitionEvent(task_id="T-8", task_event="start", status="in_progress")
    _grow(runs, DONE_RUN, 20_000, leading=f"{moved.model_dump_json()}\n")
    found = _complete(f"dop {command} --runs-dir runs ")
    if command == "close":
        assert list(found) == [OPEN_RUN]
    else:
        assert list(found) == [WAVE_RUN, OPEN_RUN, DONE_RUN, CLOSED_RUN]
        assert found[WAVE_RUN] == "running · demo · wave"
        assert found[DONE_RUN] == "completed · demo · T-8"


def test_runs_read_before_the_deadline_are_offered(runs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reconstruct = EventJournal.reconstruct

    def stuck(journal: EventJournal) -> Any:
        if journal.run_id == DONE_RUN:
            time.sleep(30)
        return reconstruct(journal)

    monkeypatch.setattr(EventJournal, "reconstruct", stuck)
    monkeypatch.setattr(completion, "DEADLINE_SECONDS", 0.3)
    assert list(_complete("dop tail --runs-dir runs ")) == [WAVE_RUN, OPEN_RUN]


def test_close_suggests_runs_that_have_not_ended_and_do_not_run(runs: Path) -> None:
    assert list(_complete("dop close --runs-dir runs ")) == [OPEN_RUN]
    with run_lock(runs, OPEN_RUN):
        assert _complete("dop close --runs-dir runs ") == {}


def test_run_ids_follow_the_policy_runs_dir(runs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Path("paths.yaml").write_text(yaml.safe_dump({"version": 1, "paths": {"runs": str(runs)}}))
    monkeypatch.setenv("DOP_POLICY", "paths.yaml")
    assert OPEN_RUN in _complete("dop tail ")


# ------------------------------------------------------------------ harnesses, preferences, routes


@pytest.mark.parametrize(
    "line",
    [
        "dop run --harness ",
        "dop plan --allow-harness ",
        "dop resume --harness ",
        "dop feedback --harness ",
    ],
)
def test_installed_harnesses(project: Path, line: str) -> None:
    assert {"claude", "agy"} <= set(_complete(line))


@pytest.mark.parametrize("command", ["run", "plan", "resume"])
def test_prefer_values(project: Path, command: str) -> None:
    assert list(_complete(f"dop {command} --prefer least-")) == ["least-busy", "least-headroom"]


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("", ["*=", "implement=", "implement:deep=", "llm="]),
        ("implement:", ["implement:deep="]),
        ("llm=", ["llm=main", "llm=spare"]),
        ("llm=main,", ["llm=main,spare"]),
        ("llm=main:least-b", ["llm=main:least-busy"]),
        ("implement:deep=s", ["implement:deep=spare"]),
    ],
)
def test_routes(project: Path, typed: str, expected: list[str]) -> None:
    assert list(_complete(f"dop run --policy policy.yaml --route {typed}")) == expected


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("", ["*=", "main=", "spare="]),
        ("ma", ["main="]),
        ("main=", ["main=5h:", "main=7d:"]),
        ("main=5h:100,", ["main=5h:100,7d:"]),
    ],
)
def test_stop_at(project: Path, typed: str, expected: list[str]) -> None:
    assert list(_complete(f"dop resume --policy policy.yaml --stop-at {typed}")) == expected


@pytest.mark.parametrize("command", ["run", "resume", "plan"])
def test_on_busy(project: Path, command: str) -> None:
    assert list(_complete(f"dop {command} --on-busy ")) == ["wait", "fallback"]


def test_routes_without_a_readable_policy(project: Path) -> None:
    assert _complete("dop run --policy missing.yaml --route ") == {}
    Path("policy.yaml").write_text("accounts: 3\n")
    assert _complete("dop run --policy policy.yaml --route ") == {}


# ------------------------------------------------------------------ --intake filters


def _intake_board() -> None:
    _board(
        "tasks.yaml",
        {"id": "T-1", "title": "a", "labels": ["host", "core"], "meta": {"milestone": "m-0", "areas": ["cli"]}},
        {
            "id": "T-2",
            "title": "b",
            "tier": "deep",
            "meta": {"milestone": "m-1", "spaced": "two words", "evil": "$(touch pwned)", "nested": {"a": 1}},
        },
        {"id": "T-3", "title": "c", "meta": {"milestone": "a,b", "bad key": "x", "k,k": "y"}},
    )


KEYS = ["status=", "label=", "labels=", "kind=", "tier=", "parent=", "areas=", "evil=", "milestone=", "spaced="]


@pytest.mark.parametrize("command", ["run", "plan"])
def test_intake_keys(project: Path, command: str) -> None:
    _intake_board()
    assert sorted(_complete(f"dop {command} --intake ")) == sorted(KEYS)


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("mile", ["milestone="]),
        ("milestone", ["milestone=", "milestone!="]),
        ("milestone!", ["milestone!="]),
        ("milestone=", ["milestone=m-0", "milestone=m-1"]),
        ("milestone!=m-1", ["milestone!=m-1"]),
        ("label!=", ["label!=core", "label!=host"]),
        ("tier=", ["tier=deep"]),
        ("status=", ["status=ready"]),
        ("areas=", ["areas=cli"]),
        ("evil=", []),
        ("spaced=", []),
        ("nope=", []),
        ("milestone=m-0,lab", ["milestone=m-0,label=", "milestone=m-0,labels="]),
        ("milestone!=m-0,label!=h", ["milestone!=m-0,label!=host"]),
    ],
)
def test_intake_clauses(project: Path, typed: str, expected: list[str]) -> None:
    _intake_board()
    assert sorted(_complete(f"dop run --intake {typed}")) == sorted(expected)
    assert not list(project.rglob("pwned*"))


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("mile", ["milestone="]),
        # bash replaces only what follows the last `=`
        ("milestone=", ["m-0", "m-1"]),
        ("milestone!=m-1", ["m-1"]),
        ("label!=h", ["host"]),
        ("milestone=m-0,label!=h", ["host"]),
        ("milestone=m-0,lab", ["m-0,label=", "m-0,labels="]),
    ],
)
def test_bash_intake(project: Path, typed: str, expected: list[str]) -> None:
    _intake_board()
    out = _protocol(
        "bash", _DOPFLOW_COMP_LINE=f"dop run --intake {typed}", _DOPFLOW_COMP_WORDBREAKS=" \t\n\"'><=;|&(:"
    )
    assert sorted(out.split("\n")) == sorted(expected)


@pytest.mark.parametrize(
    ("typed", "expected"),
    [("milestone=m-0,label!=h", ["milestone=m-0,label!=host"]), ("mile", ["milestone="])],
)
def test_zsh_intake(project: Path, typed: str, expected: list[str]) -> None:
    _intake_board()
    out = _protocol("zsh", _TYPER_COMPLETE_ARGS=f"dop plan --intake {typed}", _DOPFLOW_COMP_ZSH="1")
    assert [line.split("\t")[0] for line in out.split("\n")] == expected


@pytest.mark.parametrize(
    ("typed", "word", "expected"),
    [
        ("--intake mile", "mile", ["milestone="]),
        # PowerShell splits at a comma: the word is what follows it, and it inserts only that
        ("--intake milestone=m-0,", "", KEYS),
        ("--intake milestone=m-0,lab", "lab", ["label=", "labels="]),
        ("--intake milestone=m-0,label!=h", "label!=h", ["label!=host"]),
        ("--intake=milestone=m-0,", "", KEYS),
        ("--policy policy.yaml --route llm=main,", "", ["spare"]),
        ("--policy policy.yaml --route llm=main,sp", "sp", ["spare"]),
    ],
)
@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_powershell_words_after_a_comma(
    project: Path, shell: str, typed: str, word: str, expected: list[str]
) -> None:
    _intake_board()
    out = _protocol(shell, _TYPER_COMPLETE_ARGS=f"dop run {typed}", _TYPER_COMPLETE_WORD_TO_COMPLETE=word)
    assert sorted(line.split(":::")[0] for line in out.split("\n")) == sorted(expected)


# ------------------------------------------------------------------ shell protocols


def _protocol(shell: str, **env: str) -> str:
    result = CliRunner().invoke(app, [], prog_name="dop", env={"_DOP_COMPLETE": f"complete_{shell}", **env})
    assert result.exit_code == 0, (result.output, result.exception)
    return result.stdout.rstrip("\n")


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("--route ", ["*=", "implement=", "implement:deep=", "llm="]),
        ("--route llm", ["llm="]),
        # bash replaces only what follows the last `=` or `:`
        ("--route llm=", ["main", "spare"]),
        ("--route llm=main,sp", ["main,spare"]),
        ("--route llm=main:least-b", ["least-busy"]),
        ("--route implement:de", ["deep="]),
        ("--route implement:deep=ma", ["main"]),
        ("--route=llm=sp", ["spare"]),
        ("--only=T-2", ["T-2"]),
        # in quotes bash splits nowhere
        ("--route 'llm=sp", ["llm=spare"]),
    ],
)
def test_bash_words_with_equals_and_colon(project: Path, typed: str, expected: list[str]) -> None:
    line = f"dop run --policy policy.yaml {typed}"
    out = _protocol("bash", _DOPFLOW_COMP_LINE=line, _DOPFLOW_COMP_WORDBREAKS=" \t\n\"'><=;|&(:")
    assert out.split("\n") == expected


@pytest.mark.parametrize(
    "earlier",
    [
        '--policy "it\'s/policy.yaml"',
        "--policy it\\'s/policy.yaml",
        "--policy 'a \"b/policy.yaml'",
    ],
)
def test_bash_cuts_after_an_earlier_word_holding_a_quote(project: Path, earlier: str) -> None:
    for directory in ("it's", 'a "b'):
        Path(directory).mkdir()
        shutil.copy("policy.yaml", f"{directory}/policy.yaml")
    line = f"dop run {earlier} --route llm=sp"
    out = _protocol("bash", _DOPFLOW_COMP_LINE=line, _DOPFLOW_COMP_WORDBREAKS=" =:")
    assert out == "spare"


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        # bash replaces what follows the quote, so the value goes without what was typed before it
        ("--route llm='sp", "spare"),
        ('--route llm=main,"sp', "spare"),
        ('--route="llm=sp', "llm=spare"),
        ('--route llm="a\\"b" --route llm=\'sp', "spare"),
        ('--route "llm=sp', "llm=spare"),
    ],
)
def test_bash_quote_that_opens_inside_the_word(project: Path, typed: str, expected: str) -> None:
    line = f"dop run --policy policy.yaml {typed}"
    out = _protocol("bash", _DOPFLOW_COMP_LINE=line, _DOPFLOW_COMP_WORDBREAKS=" =:\"'")
    assert out == expected


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        # bash breaks the word only at an unquoted and unescaped `=` or `:`
        ('--route "llm=main",sp', "llm=main,spare"),
        ("--route 'llm=main',sp", "llm=main,spare"),
        ("--route llm\\=sp", "llm=spare"),
        ('--route "llm"=sp', "spare"),
        ('--route="llm=main",sp', "llm=main,spare"),
    ],
)
def test_bash_keeps_what_a_quoted_or_escaped_break_does_not_cut(project: Path, typed: str, expected: str) -> None:
    line = f"dop run --policy policy.yaml {typed}"
    out = _protocol("bash", _DOPFLOW_COMP_LINE=line, _DOPFLOW_COMP_WORDBREAKS=" =:\"'")
    assert out == expected


def test_bash_keeps_the_word_when_colon_is_no_word_break(project: Path) -> None:
    line = "dop run --policy policy.yaml --route implement:de"
    out = _protocol("bash", _DOPFLOW_COMP_LINE=line, _DOPFLOW_COMP_WORDBREAKS=" =")
    assert out == "implement:deep="


def test_zsh_candidates_are_plain_lines(project: Path) -> None:
    out = _protocol("zsh", _TYPER_COMPLETE_ARGS="dop run --only ", _DOPFLOW_COMP_ZSH="1")
    assert out.split("\n") == [
        "T-1\tEvil $(touch pwned) `touch pwned` [/red] second line",
        "T-2\tSecond",
    ]


def _as_an_old_zsh_script(code: str, project: Path) -> str:
    """What the zsh script Typer writes does with the reply to `dop run --only `: it `eval`s it."""
    script = f"""
_files() {{ echo files; }}
_arguments() {{ printf '%s\\n' "$@"; }}
eval $(env _TYPER_COMPLETE_ARGS="dop run --only " _DOP_COMPLETE=complete_zsh {shlex.quote(sys.executable)} -c {shlex.quote(code)})
"""
    done = subprocess.run(
        ["bash", "--norc", "-c", script], cwd=project, check=True, capture_output=True, text=True, timeout=60
    )
    assert not list(project.rglob("pwned*"))
    return done.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_an_installed_zsh_script_of_typer_evaluates_no_board_text(project: Path) -> None:
    _board("tasks.yaml", {"id": "T-1", "title": "Fix $(touch pwned) `touch pwned2`; touch pwned3"})
    code = "from dopflow.cli import app; app(prog_name='dop')"
    assert _as_an_old_zsh_script(code, project) == "files\n"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_typers_own_zsh_completion_gets_no_board_text(project: Path) -> None:
    """Without dopflow's shell classes Typer answers, and its zsh reply is evaluated."""
    _board("tasks.yaml", {"id": "T-1", "title": "Fix \\$(touch pwned)"})
    code = (
        "import sys; sys.modules['dopflow.completion_shells'] = None; "
        "from dopflow.cli import app; app(prog_name='dop')"
    )
    out = _as_an_old_zsh_script(code, project)
    assert "T-1" in out and "touch" not in out


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_powershell_candidates(project: Path, shell: str) -> None:
    out = _protocol(
        shell, _TYPER_COMPLETE_ARGS="dop run --only T-2", _TYPER_COMPLETE_WORD_TO_COMPLETE="T-2"
    )
    assert out == "T-2:::Second"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (["dop", "run", "--policy", "policy.yaml", "--route", "llm", "=", "sp"], ["spare"]),
        (["dop", "run", "--policy", "policy.yaml", "--route", "implement", ":", "de"], ["deep="]),
        (["dop", "run", "--only", "T-"], ["T-1", "T-2"]),
        (["dop", "run", "--intake", "milestone", "=", "m-"], ["m-0"]),
        (["dop", "run", "--intake", "label!", "=", "ho"], ["host"]),
    ],
)
def test_the_bash_script_completes_in_bash(project: Path, words: list[str], expected: list[str]) -> None:
    """The script of `--show-completion bash`, called as bash calls it: `COMP_WORDS` split at `=`
    and `:`, `COMP_LINE` as typed."""
    _board(
        "tasks.yaml",
        {"id": "T-1", "title": "a", "labels": ["host"], "meta": {"milestone": "m-0"}},
        {"id": "T-2", "title": "b"},
    )
    env = {**os.environ, "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    script = subprocess.run(
        ["dop", "--show-completion", "bash"],
        env={**env, "_TYPER_COMPLETE_TEST_DISABLE_SHELL_DETECTION": "1"},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    line = " ".join(words).replace(" = ", "=").replace(" : ", ":")
    call = f"""{script}
COMP_WORDS=({shlex.join(words)}); COMP_CWORD={len(words) - 1}
COMP_LINE={shlex.quote(line)}; COMP_POINT=${{#COMP_LINE}}
_dop_completion dop
printf '%s\\n' "${{COMPREPLY[@]}}"
"""
    out = subprocess.run(
        ["bash", "--norc", "-c", call], env=env, capture_output=True, text=True, check=True, timeout=60
    )
    assert out.stdout.split() == expected
    assert not (project / "pwned").exists()


def test_dop_completes_without_its_own_shell_classes() -> None:
    """A Typer whose completion internals differ leaves `dop` and Typer's own completion working."""
    code = "import sys; sys.modules['dopflow.completion_shells'] = None; from dopflow.cli import app; app(prog_name='dop')"
    env = {
        **os.environ,
        "_DOP_COMPLETE": "complete_bash",
        "COMP_WORDS": "dop\nru",
        "COMP_CWORD": "1",
    }
    done = subprocess.run(
        [sys.executable, "-c", code], check=True, env=env, capture_output=True, text=True, timeout=60
    )
    assert (done.stdout.split(), done.stderr) == (["run"], "")


def test_typer_is_bounded_to_the_releases_completion_works_on() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert "typer>=0.26" in project["dependencies"]


# ------------------------------------------------------------------ show and install


def test_shellingham_is_a_dependency() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert any(d.startswith("shellingham>=") for d in project["dependencies"])


MARKERS = {
    "bash": "_DOPFLOW_COMP_LINE",
    "zsh": "compadd",
    "fish": "complete --command dop",
    "pwsh": "Register-ArgumentCompleter",
}


@pytest.mark.parametrize("shell", MARKERS)
def test_show_completion_of_the_detected_shell(shell: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("_TYPER_COMPLETE_TEST_DISABLE_SHELL_DETECTION", raising=False)
    monkeypatch.setattr(shellingham, "detect_shell", lambda *a, **kw: (shell, f"/bin/{shell}"))
    result = CliRunner().invoke(app, ["--show-completion"], prog_name="dop")
    assert result.exit_code == 0, result.output
    assert MARKERS[shell] in result.output
    if shell == "zsh":
        assert "eval" not in result.output


@pytest.mark.parametrize(
    ("shell", "installed"),
    [
        ("bash", ".bash_completions/dop.sh"),
        ("zsh", ".zfunc/_dop"),
        ("fish", ".config/fish/completions/dop.fish"),
        ("pwsh", "profile.ps1"),
    ],
)
def test_install_completion_into_a_temporary_home(
    shell: str, installed: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    if shell == "pwsh":  # Typer asks PowerShell itself for the profile path
        fake = tmp_path / "bin" / "pwsh"
        fake.parent.mkdir()
        fake.write_text(f"#!/bin/sh\ncase \"$*\" in *echo*) echo '{home}/profile.ps1' ;; esac\n")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("_TYPER_COMPLETE_TEST_DISABLE_SHELL_DETECTION", raising=False)
    monkeypatch.setattr(shellingham, "detect_shell", lambda *a, **kw: (shell, shell))
    result = CliRunner().invoke(app, ["--install-completion"], prog_name="dop")
    assert result.exit_code == 0, result.output
    assert MARKERS[shell] in (home / installed).read_text(encoding="utf-8")


# ------------------------------------------------------------------ startup


def test_the_command_line_imports_nothing_heavy() -> None:
    """A tab press builds the whole command line: what a command needs, it imports when it runs."""
    code = "import sys, dopflow.cli; print('\\n'.join(sys.modules))"
    loaded = set(
        subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
        ).stdout.split()
    )
    heavy = {"pydantic", "yaml", "asyncio", "dopflow.schema", "dopflow.journal", "dopflow.engine"}
    assert not loaded & {*heavy, "dopflow.protocols", "dopflow.plugins", "dopflow_pm.daemon"}
