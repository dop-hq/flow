"""A prompt larger than one argument reaches agy as a stream-json user message on stdin. The `agy`
here is a fake script."""

import asyncio
import json
import sys
from pathlib import Path

from dopflow.protocols import SessionRequest
from dopflow_agy.harness import AgyHarness

FAKE = """
import json, sys
received = sys.stdin.read()
response = json.dumps({"argv": sys.argv[1:], "stdin": received})
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "conversation_id": "c1", "response": response}}))
"""


def _session(tmp_path: Path, prompt: str, resume: str | None = None) -> dict[str, object]:
    fake = tmp_path / "agy"
    fake.write_text(f"#!{sys.executable}\n{FAKE}", encoding="utf-8")
    fake.chmod(0o755)
    req = SessionRequest(cwd=tmp_path, prompt=prompt, model="m", resume_session_id=resume)
    res = asyncio.run(AgyHarness(bin=str(fake), config_dir=tmp_path).run(req))
    assert res.ok, res.error
    return json.loads(res.text)


def test_a_200_kib_prompt_arrives_whole_as_one_user_message(tmp_path: Path) -> None:
    prompt = "start\n" + "é" * (100 * 1024) + "\nend"
    seen = _session(tmp_path, prompt, resume="c0")
    stdin = seen["stdin"]
    assert isinstance(stdin, str) and stdin.count("\n") == 1
    assert json.loads(stdin) == {"event": "user", "message": {"content": prompt}}
    argv = seen["argv"]
    assert isinstance(argv, list)
    assert "-p" not in argv
    assert argv[:2] == ["--input-format", "stream-json"]
    assert argv[argv.index("--conversation") + 1] == "c0"
    assert argv[argv.index("--output-format") + 1] == "stream-json"


def test_a_small_prompt_stays_an_argument(tmp_path: Path) -> None:
    seen = _session(tmp_path, "small")
    assert seen["stdin"] == ""
    assert seen["argv"][:2] == ["-p", "small"]  # type: ignore[index]
