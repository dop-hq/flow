"""`dopflow.notifiers` plugin (`pr-live`): one live section of the wave run in the wave's PR body.

Updates at round start, each unit end, each verify result and round end, never per node. The forge
command (`gh` by default) reads and edits the pull request; nothing is pushed. While the land
branch has no pull request, an event updates the round's state only; the next event after the pull
request exists shows it. A failing forge command raises `LivePrUnavailable`: the engine journals a
raising notifier as `notifier_failed` and the run goes on.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from dopflow.plugin import (
    NotifierEvent,
    RoundEnded,
    RoundStarted,
    UnitEnded,
    VerifyResults,
    resolve_runs_dir,
)
from dopflow_pr_live.section import RoundState, UnitState, merge_section, render_section

DEFAULT_BRANCH = "wave/{round_id}"
DEFAULT_LABEL = "wave:red"
STATE_FILE = "pr-live.json"
# all `gh pr view <branch>` writes to stderr, with exit code 1, for a branch without a pull request
NO_PR_STDERR = 'no pull requests found for branch "{branch}"'


class LivePrUnavailable(RuntimeError):
    """The wave's pull request cannot be read or edited: a failing forge command or an unreadable answer."""


def _runs_dir() -> Path:
    """The runs directory the notifying engine exports as `$DOP_RUNS_DIR`; without an engine, the one
    the policy of `$DOP_POLICY` sets."""
    exported = os.environ.get("DOP_RUNS_DIR", "")
    if exported:
        return Path(exported)
    policy = os.environ.get("DOP_POLICY", "").strip()
    return resolve_runs_dir(Path.cwd(), Path(policy).expanduser() if policy else None)


class PrLiveNotifier:
    """Keeps the marked live section of the wave PR's body current.

    Built without arguments; options come from the environment: `DOP_FORGE_CMD` (forge command,
    default `gh`), `DOP_LIVE_PR_BRANCH` (land branch template with `{round_id}`, default
    `wave/{round_id}`) and `DOP_LIVE_PR_LABEL` (red label, default `wave:red`). The keyword
    arguments are for tests and embedding.
    """

    name: str = "pr-live"
    contract_version: str = "4.15"  # dopflow.plugin contract this notifier is built against

    def __init__(
        self,
        *,
        forge_cmd: str | None = None,
        branch_template: str | None = None,
        label: str | None = None,
        runs_dir: Path | None = None,
        cwd: Path | None = None,
    ) -> None:
        self._forge = shlex.split(forge_cmd or os.environ.get("DOP_FORGE_CMD") or "gh")
        self._branch_template = branch_template or os.environ.get("DOP_LIVE_PR_BRANCH") or DEFAULT_BRANCH
        self._label = label or os.environ.get("DOP_LIVE_PR_LABEL") or DEFAULT_LABEL
        self._runs_dir = runs_dir
        self._cwd = cwd or Path.cwd()
        self._rounds: dict[str, RoundState] = {}

    # ------------------------------------------------------------------ events

    def notify(self, event: NotifierEvent) -> None:
        """Fold `event` into the round's state and rewrite the PR's live section."""
        round_id = getattr(event, "round_id", None)
        if not round_id:
            return
        if isinstance(event, RoundStarted):
            state = self._state(round_id)
            state.phase = "running"
            for unit in event.units:
                state.units.setdefault(unit, UnitState())
            red = False
        elif isinstance(event, UnitEnded):
            state = self._state(round_id)
            state.units[event.unit_id] = self._unit_state(event)
            red = False
        elif isinstance(event, VerifyResults):
            state = self._state(round_id)
            state.verify = self._verify_text(event)
            red = False  # one unit's red verify is no red wave; the section shows it
        elif isinstance(event, RoundEnded):
            state = self._state(round_id)
            state.phase = self._phase_text(event)
            red = not event.ok
            if red:
                state.red_reason = f"round ended without success: {event.error or 'no reason recorded'}"
                state.red_log = str(self._runs() / round_id)
            else:
                state.red_reason = ""
        else:
            return
        self._save(state)
        self._publish(state, red=red, ended_ok=isinstance(event, RoundEnded) and event.ok)

    # ------------------------------------------------------------------ state

    def _runs(self) -> Path:
        return self._runs_dir if self._runs_dir is not None else _runs_dir()

    def _state(self, round_id: str) -> RoundState:
        if round_id in self._rounds:
            return self._rounds[round_id]
        path = self._runs() / round_id / STATE_FILE
        state = RoundState(round_id=round_id)
        try:
            state = RoundState.from_json(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self._rounds[round_id] = state
        return state

    def _save(self, state: RoundState) -> None:
        path = self._runs() / state.round_id / STATE_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(state.to_json(), indent=2), encoding="utf-8")
        except OSError:
            pass  # the in-memory state still serves this process

    @staticmethod
    def _unit_state(event: UnitEnded) -> UnitState:
        rounds: int | None = None
        reason = event.error or ""
        if event.report:
            tasks = event.report.get("tasks") or []
            rounds = sum(len(t.get("review_rounds") or []) for t in tasks if isinstance(t, dict))
            if not reason:
                for t in tasks:
                    park = t.get("park") if isinstance(t, dict) else None
                    if isinstance(park, dict) and park.get("reason"):
                        reason = str(park["reason"])
                        break
        if event.status == "parked" and not reason:
            reason = "no reason recorded"
        return UnitState(
            status=event.status, landed=event.landed, reason=reason, review_rounds=rounds, run_id=event.run_id
        )

    @staticmethod
    def _open_findings(event: VerifyResults) -> str:
        n = len(event.open_findings)
        return f"{n} open finding{'s' if n != 1 else ''}"

    def _verify_text(self, event: VerifyResults) -> str:
        met = sum(1 for c in event.criteria if c.get("met"))
        result = "green" if event.ok else "red"
        return f"{result} for `{event.unit_id}` ({met}/{len(event.criteria)} criteria met, {self._open_findings(event)})"

    @staticmethod
    def _phase_text(event: RoundEnded) -> str:
        if not event.ok:
            return "ended, not ok"
        return "ended ok, landed" if event.landed else "ended ok, not landed"

    # ------------------------------------------------------------------ forge

    def _publish(self, state: RoundState, *, red: bool, ended_ok: bool) -> None:
        branch = self._branch_template.format(round_id=state.round_id)
        run_folder = self._runs() / state.round_id
        problems: list[str] = []
        pr = self._view(branch)
        if pr is None:
            return
        body = merge_section(str(pr.get("body") or ""), render_section(state, str(run_folder)))
        if body != (pr.get("body") or ""):
            self._with_file(body, lambda path: self._forge_run(["pr", "edit", branch, "--body-file", path]))
        if red:
            self._mark_red(state, branch, pr, run_folder, problems)
        elif ended_ok and state.labelled:
            try:
                self._forge_run(["pr", "edit", branch, "--remove-label", self._label])
                state.labelled = False
                state.red_commented = False
                self._save(state)
            except LivePrUnavailable as exc:
                problems.append(str(exc))
        if problems:
            raise LivePrUnavailable("; ".join(problems))

    def _mark_red(
        self, state: RoundState, branch: str, pr: dict[str, Any], run_folder: Path, problems: list[str]
    ) -> None:
        steps: list[tuple[str, list[str]]] = []
        if not pr.get("isDraft", True):
            steps.append(("draft", ["pr", "ready", branch, "--undo"]))
        if not state.labelled:
            steps.append(("label", ["pr", "edit", branch, "--add-label", self._label]))
        for what, args in steps:
            try:
                self._forge_run(args)
                if what == "label":
                    state.labelled = True
            except LivePrUnavailable as exc:
                problems.append(str(exc))
        if not state.red_commented:
            comment = f"Wave `{state.round_id}` is red: {state.red_reason}\n\nLog path: `{state.red_log or run_folder}`\n"
            try:
                self._with_file(comment, lambda path: self._forge_run(["pr", "comment", branch, "--body-file", path]))
                state.red_commented = True
            except LivePrUnavailable as exc:
                problems.append(str(exc))
        self._save(state)

    def _view(self, branch: str) -> dict[str, Any] | None:
        """The pull request of `branch`, or None while the branch has none."""
        args = ["pr", "view", branch, "--json", "body,isDraft"]
        proc = self._forge_call(args)
        if proc.returncode == 1 and proc.stderr.strip() == NO_PR_STDERR.format(branch=branch):
            return None
        out = self._checked(args, proc)
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise LivePrUnavailable(f"no readable pull request for branch {branch}: {exc}") from exc
        if not isinstance(data, dict):
            raise LivePrUnavailable(f"no readable pull request for branch {branch}")
        return data

    def _forge_run(self, args: list[str]) -> str:
        return self._checked(args, self._forge_call(args))

    def _forge_call(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        cmd = [*self._forge, *args]
        try:
            return subprocess.run(cmd, cwd=str(self._cwd), capture_output=True, text=True, check=False, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise LivePrUnavailable(f"{self._forge[0]} {' '.join(args[:2])} failed: {exc}") from exc

    def _checked(self, args: list[str], proc: subprocess.CompletedProcess[str]) -> str:
        """The stdout of a forge call; raises `LivePrUnavailable` when it failed."""
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            raise LivePrUnavailable(
                f"{self._forge[0]} {' '.join(args[:2])} failed ({proc.returncode}): {detail[0] if detail else 'no output'}"
            )
        return proc.stdout

    @staticmethod
    def _with_file(text: str, fn: Any) -> None:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="", suffix=".md", dir=os.environ.get("TMPDIR") or None, delete=False
        ) as fh:
            fh.write(text)
            path = Path(fh.name)
        try:
            fn(str(path))
        finally:
            path.unlink(missing_ok=True)
