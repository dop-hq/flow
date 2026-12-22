"""The Entire findings recipe: notifier and step turn recorded findings into `entire` commands, offline."""

import importlib.util
import json
import shlex
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import TypeAdapter

from dopflow.plugin import NotifierEvent

ROOT = Path(__file__).resolve().parent.parent
BASE = ["entire", "trail", "finding", "add", "--branch", "entire/trail-7"]


def _module() -> ModuleType:
    path = ROOT / "examples" / "recipes" / "entire_findings.py"
    spec = importlib.util.spec_from_file_location("entire_findings", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _events() -> list[NotifierEvent]:
    adapter: TypeAdapter[NotifierEvent] = TypeAdapter(NotifierEvent)
    lines = (ROOT / "tests" / "data" / "entire_findings.jsonl").read_text(encoding="utf-8").splitlines()
    return [adapter.validate_python(json.loads(line)) for line in lines]


def test_landed_findings_are_posted_with_an_explicit_branch() -> None:
    sent: list[list[str]] = []
    notifier = _module().EntireFindingsNotifier(branch="entire/trail-7", runner=lambda a: sent.append(list(a)))
    for event in _events():
        notifier.notify(event)
    notifier.flush()
    assert sent == [
        [*BASE, "--file", "src/a.py", "--line", "12", "--severity", "high", "--body", "Unchecked input"],
        [*BASE, "--file", "src/b.py", "--severity", "low", "--body", "Moved by the landing"],
    ]


def test_a_failing_entire_command_is_raised_by_the_next_notify() -> None:
    def broken(argv: Any) -> object:
        raise OSError("entire: not found")

    notifier = _module().EntireFindingsNotifier(branch="entire/trail-7", runner=broken)
    landed, other = _events()
    notifier.notify(landed)
    notifier.flush()
    with pytest.raises(RuntimeError, match="entire: not found"):
        notifier.notify(other)


def test_a_notifier_without_a_trail_branch_raises() -> None:
    notifier = _module().EntireFindingsNotifier(branch="", runner=lambda argv: None)
    with pytest.raises(RuntimeError):
        notifier.notify(_events()[0])


def test_a_round_review_step_posts_the_recorded_findings_as_the_engine_quotes_them() -> None:
    recorded = (ROOT / "tests" / "data" / "entire_round_findings.json").read_text(encoding="utf-8")
    # the engine renders `{{review.findings}}` in an exec cmd through shlex.quote
    cmd = f"python entire_findings.py --branch entire/trail-7 {shlex.quote(recorded.strip())}"
    argv = shlex.split(cmd)[2:]
    sent: list[list[str]] = []
    assert _module().main(argv, runner=lambda a: sent.append(list(a))) == 0
    assert sent == [
        [*BASE, "--file", "src/d.py", "--line", "7", "--severity", "medium", "--body", 'Off by one; it "breaks" $HOME']
    ]
