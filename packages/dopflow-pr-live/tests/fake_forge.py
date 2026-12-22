"""A fake forge command: a PR kept in a JSON file; every call is appended to a log. No network."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    store = Path(os.environ["FAKE_FORGE_DIR"])
    pr_file, log = store / "pr.json", store / "calls.jsonl"
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")
    if (store / "fail").exists():
        print("forge exploded", file=sys.stderr)
        return 1
    if not pr_file.exists():
        print("no pull requests found for branch", file=sys.stderr)
        return 1
    pr = json.loads(pr_file.read_text(encoding="utf-8"))
    cmd = argv[:2]
    if cmd == ["pr", "view"]:
        print(json.dumps({"body": pr["body"], "isDraft": pr["isDraft"]}))
    elif cmd == ["pr", "edit"]:
        if "--body-file" in argv:
            with open(argv[argv.index("--body-file") + 1], encoding="utf-8", newline="") as f:
                pr["body"] = f.read()
        if "--add-label" in argv:
            pr["labels"].append(argv[argv.index("--add-label") + 1])
        if "--remove-label" in argv:
            pr["labels"].remove(argv[argv.index("--remove-label") + 1])
    elif cmd == ["pr", "ready"]:
        pr["isDraft"] = "--undo" in argv
    elif cmd == ["pr", "comment"]:
        with open(argv[argv.index("--body-file") + 1], encoding="utf-8") as f:
            pr["comments"].append(f.read())
    else:
        return 2
    pr_file.write_text(json.dumps(pr), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
