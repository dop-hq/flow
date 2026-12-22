"""The environment of lane processes: exec nodes and runner sessions.

A lane process inherits dop's environment minus dop's own footprint. When dop runs
in a virtual environment (sys.prefix != sys.base_prefix), that venv's bin directory
leaves PATH and VIRTUAL_ENV leaves the environment when it names that venv, so a tool
missing from the lane never resolves to dop's own copy. Every other variable and PATH
entry passes on unchanged and in order; dopflow never adds to PATH. Lane processes
reach dop through DOP_BIN, the absolute path of the running dop executable.

Git never waits for input in a lane: GIT_EDITOR and GIT_SEQUENCE_EDITOR are `true`, GIT_PAGER and
PAGER are `cat`, and GIT_TERMINAL_PROMPT is `0`, so a command that would open an editor or a pager or
ask for a credential on the terminal ends at once. A value the operator's environment sets wins, and a
node's own env wins over both.

Each agent session and exec node gets its own TMPDIR under the OS temp directory
(`<tempdir>/dopflow/<run-id>/<flow>_<node>-<attempt>`), outside the repository and workspace tree,
set by the engine as the node's env, created before the node starts and removed when the node ends.

With credentials withheld (policy.yaml `enforcement.isolate_credentials`), the listed
variables leave the environment and git's credential helpers are disabled through
GIT_CONFIG_COUNT/GIT_CONFIG_KEY_n/GIT_CONFIG_VALUE_n and GIT_CONFIG_PARAMETERS (`credential.helper`
set empty, which resets the helper list), appended after any entries the environment already
carries. No git config file is written.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

NON_INTERACTIVE_GIT: Mapping[str, str] = {
    "GIT_EDITOR": "true",
    "GIT_SEQUENCE_EDITOR": "true",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
}
"""Lane defaults that keep git from waiting for an editor, a pager or a terminal prompt."""


def _venv_bin(prefix: str) -> Path:
    return Path(prefix) / ("Scripts" if os.name == "nt" else "bin")


def _same_path(a: str | Path, b: str | Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def running_dop() -> str:
    """Absolute path of the running dop executable."""
    argv0 = sys.argv[0] if sys.argv else ""
    if Path(argv0).stem == "dop":
        found = argv0 if os.sep in argv0 else shutil.which(argv0)
        if found:
            return str(Path(found).absolute())
    candidate = _venv_bin(sys.prefix) / "dop"
    if candidate.exists():
        return str(candidate.absolute())
    found = shutil.which("dop")
    return str(Path(found).absolute()) if found else str(candidate.absolute())


def _disable_credential_helpers(env: dict[str, str]) -> None:
    raw = env.get("GIT_CONFIG_COUNT", "").strip()
    count = int(raw) if raw.isdigit() else 0
    env[f"GIT_CONFIG_KEY_{count}"] = "credential.helper"
    env[f"GIT_CONFIG_VALUE_{count}"] = ""
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    # git reads GIT_CONFIG_PARAMETERS (the `git -c` channel) after the GIT_CONFIG_* entries: an
    # inherited helper there would come back, so the empty helper also goes last in that channel
    params = env.get("GIT_CONFIG_PARAMETERS", "").strip()
    env["GIT_CONFIG_PARAMETERS"] = f"{params} 'credential.helper='".strip()


def lane_environment(
    node_env: Mapping[str, str],
    *,
    base: Mapping[str, str] | None = None,
    prefix: str | None = None,
    base_prefix: str | None = None,
    dop_bin: str | None = None,
    withhold_credentials: Sequence[str] | None = None,
) -> dict[str, str]:
    """Build a lane process environment from `base` (default os.environ) plus `node_env`.

    `prefix`, `base_prefix` and `dop_bin` default to the running interpreter and dop.
    `withhold_credentials` lists the variables the process runs without and disables git's
    credential helpers for it; None leaves credentials alone.
    """
    env = {**os.environ} if base is None else dict(base)
    prefix = sys.prefix if prefix is None else prefix
    base_prefix = sys.base_prefix if base_prefix is None else base_prefix
    if not _same_path(prefix, base_prefix):
        bin_dir = _venv_bin(prefix)
        if "PATH" in env:
            entries = env["PATH"].split(os.pathsep)
            env["PATH"] = os.pathsep.join(e for e in entries if not (e and _same_path(e, bin_dir)))
        venv = env.get("VIRTUAL_ENV")
        if venv and _same_path(venv, prefix):
            del env["VIRTUAL_ENV"]
    env["DOP_BIN"] = running_dop() if dop_bin is None else dop_bin
    for name, value in NON_INTERACTIVE_GIT.items():
        env.setdefault(name, value)
    env.update(node_env)
    if withhold_credentials is not None:
        for name in withhold_credentials:
            env.pop(name, None)
        _disable_credential_helpers(env)
    return env
