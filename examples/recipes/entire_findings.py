"""Recipe: posts review findings on an Entire trail with `entire trail finding add`.

Two entry points share `finding_command`:

- `EntireFindingsNotifier`, a `dopflow.notifiers` plugin, posts the findings of a `RunLanded` event;
- `main`, a command line, posts a findings list given as JSON, for an `exec` step of a flow:
  `python entire_findings.py --branch <trail branch> '<findings json>'`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from dopflow.plugin import NotifierEvent, RunLanded

Runner = Callable[[Sequence[str]], object]

log = logging.getLogger(__name__)


def _run(argv: Sequence[str]) -> object:
    return subprocess.run(list(argv), check=True, capture_output=True, text=True, timeout=60)


def finding_command(branch: str, finding: dict[str, Any]) -> list[str]:
    """The `entire` command that adds one finding to the trail on `branch`."""
    argv = ["entire", "trail", "finding", "add", "--branch", branch, "--file", str(finding["file"])]
    if finding.get("line") is not None:
        argv += ["--line", str(finding["line"])]
    return [*argv, "--severity", str(finding["severity"]), "--body", str(finding["body"])]


def actionable(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in findings if f.get("actionable", True)]


class EntireFindingsNotifier:
    """Posts the findings of each `RunLanded` event, re-anchored to the landed commit.

    `DOP_ENTIRE_BRANCH` names the trail branch (required), so no attached worktree is needed.
    `notify` only queues the commands and one worker thread runs them, so no lane waits for
    Entire. A command that fails is logged and its error is raised by the next `notify`, which
    dopflow journals as `notifier_failed`.
    """

    name = "entire-findings"
    contract_version = "4.14"  # dopflow.plugin contract this notifier is built against

    def __init__(self, branch: str | None = None, runner: Runner = _run) -> None:
        self.branch = branch or os.environ.get("DOP_ENTIRE_BRANCH", "")
        self.runner = runner
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._errors: list[BaseException] = []

    def _done(self, command: list[str], future: Future[object]) -> None:
        error = future.exception()
        if error is not None:
            log.warning("%s failed: %s", " ".join(command[:5]), getattr(error, "stderr", None) or error)
            self._errors.append(error)

    def notify(self, event: NotifierEvent) -> None:
        if self._errors:
            raise RuntimeError(f"an earlier entire command failed: {self._errors.pop(0)}")
        if not isinstance(event, RunLanded):
            return
        if not self.branch:
            raise RuntimeError("DOP_ENTIRE_BRANCH names no trail branch")
        for finding in actionable(event.findings):
            command = finding_command(self.branch, finding)
            self._pool.submit(self.runner, command).add_done_callback(
                lambda future, command=command: self._done(command, future)
            )

    def flush(self) -> None:
        """Wait until every queued command ran."""
        self._pool.submit(lambda: None).result()


def main(argv: Sequence[str] | None = None, runner: Runner = _run) -> int:
    parser = argparse.ArgumentParser(description="Post review findings to an Entire trail")
    parser.add_argument("--branch", required=True, help="the trail branch")
    parser.add_argument("findings", help="the findings as a JSON list")
    args = parser.parse_args(argv)
    findings = json.loads(args.findings)
    if not isinstance(findings, list):
        parser.error("findings is no JSON list")
    for finding in actionable(findings):
        runner(finding_command(args.branch, finding))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
