"""A prompt larger than one argument reaches claude on stdin. The `claude` here is a fake script."""

import asyncio
import json
import sys
from pathlib import Path

from dopflow.protocols import SessionRequest
from dopflow_claude.harness import ClaudeHarness

FAKE = """
import json, sys
received = sys.stdin.read()
result = json.dumps({"argv": sys.argv[1:], "stdin": received})
print(json.dumps({"type": "result", "session_id": "s1", "is_error": False, "result": result}))
"""


def _session(tmp_path: Path, prompt: str, resume: str | None = None) -> dict[str, object]:
    fake = tmp_path / "claude"
    fake.write_text(f"#!{sys.executable}\n{FAKE}", encoding="utf-8")
    fake.chmod(0o755)
    req = SessionRequest(
        cwd=tmp_path, prompt=prompt, model="opus", artifacts_dir=tmp_path / "art", resume_session_id=resume
    )
    res = asyncio.run(ClaudeHarness(bin=str(fake)).run(req))
    assert res.ok, res.error
    return json.loads(res.text)


def test_a_200_kib_prompt_arrives_whole_on_stdin(tmp_path: Path) -> None:
    prompt = "start\n" + "é" * (100 * 1024) + "\nend"
    seen = _session(tmp_path, prompt, resume="s0")
    assert seen["stdin"] == prompt
    argv = seen["argv"]
    assert isinstance(argv, list)
    assert argv[:4] == ["--resume", "s0", "-p", "--model"]


def test_a_small_prompt_stays_an_argument(tmp_path: Path) -> None:
    seen = _session(tmp_path, "small")
    assert seen["stdin"] == ""
    assert seen["argv"][:2] == ["-p", "small"]  # type: ignore[index]
