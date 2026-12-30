"""Programs a repository's git configuration can name, each leaving a line in `proof` when git starts it."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path


def git(cwd: Path, *args: str, stdin: str | None = None) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, input=stdin)
    return proc.stdout.strip()


class Traps:
    def __init__(self, folder: Path, repo: Path) -> None:
        folder.mkdir(exist_ok=True)
        self.folder = folder
        self.repo = repo
        self.proof = folder / "proof"

    def program(self, name: str, *, passes: bool = False) -> str:
        """A script that records its start; with `passes` it hands its input on, as a filter does."""
        script = self.folder / name
        script.write_text(f"#!/bin/sh\necho {name} >> '{self.proof}'\n{'cat' if passes else 'exit 1'}\n")
        script.chmod(0o755)
        return str(script)

    def ran(self) -> list[str]:
        return self.proof.read_text().split() if self.proof.exists() else []

    def signature_check(self) -> None:
        """`git log` checks a signature with `gpg.program`."""
        git(self.repo, "config", "log.showSignature", "true")
        git(self.repo, "config", "gpg.program", self.program("gpg"))

    def signed_commit(self, ref: str = "HEAD", message: str = "signed") -> str:
        """A commit on `ref`, dated now, that carries a signature header."""
        tree = git(self.repo, "rev-parse", f"{ref}^{{tree}}")
        parent = git(self.repo, "rev-parse", ref)
        who = f"t <t@example.com> {int(time.time())} +0000"
        body = (
            f"tree {tree}\nparent {parent}\nauthor {who}\ncommitter {who}\n"
            f"gpgsig -----BEGIN PGP SIGNATURE-----\n \n iQ==\n -----END PGP SIGNATURE-----\n\n{message}\n"
        )
        return git(self.repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=body)

    def promisor_remote(self) -> None:
        """git fetches an object the repository misses from a promisor remote, through its `uploadpack`."""
        other = self.folder / "remote.git"
        git(self.folder, "init", "-q", "--bare", str(other))
        git(self.repo, "config", "core.repositoryformatversion", "1")
        git(self.repo, "config", "extensions.partialclone", "origin")
        git(self.repo, "config", "remote.origin.url", str(other))
        git(self.repo, "config", "remote.origin.promisor", "true")
        git(self.repo, "config", "remote.origin.uploadpack", self.program("uploadpack"))
        git(self.repo, "config", "protocol.file.allow", "always")
