# Security Policy

`dopflow` orchestrates coding agents (`agent` nodes) and shell commands (`exec` nodes) that read files, edit repositories and execute arbitrary code — including tests written by agents — on the machine running `dop`.

## Current isolation and limitations

By design ([ADR-0001](docs/adr/0001-architecture.md), P4), `dopflow` is opt-in: it does not modify the host environment or enforce isolation unless configured in your local `policy.yaml` (see [docs/reference/policy.md](docs/reference/policy.md#enforcement)). Run `dop plan <workflow.yaml>` to see the actual enforcement status of every node before running.

Here is what `dopflow` isolates today and what it does **not** isolate:

- **Access levels (`read-only`, `worktree-write`, `base-write`, `lane-push`):** A module's `access` field declares intent; on its own it is not a security boundary. Enforcement depends on the machine's `policy.yaml`, and `dop plan` explicitly reports `not enforced` for any node without an active provider.
- **Sandboxes (`enforcement.sandbox`):** `dopflow` supports pluggable sandbox providers via the `dopflow.sandboxes` entry-point group (`SandboxProvider`). Today, `none` is the only built-in sandbox name — it enforces nothing and changes nothing in the environment. No OS-level sandbox provider (such as bubblewrap or Landlock) ships built-in yet; operators must install and configure a separate provider. When a provider is configured, `dop run` wraps every matching `exec` and `agent` process and refuses to run a confined node on a runner adapter that does not advertise `applies_sandbox`. Command regexes and client-side git hooks are not security boundaries and `dopflow` ships none.
- **Disposable checkouts (`enforcement.read_only: disposable-checkout`):** Opt-in (default `lane`). Runs `read-only` nodes in a temporary detached worktree populated from a lane snapshot and deletes the copy after the attempt. This protects the lane's working tree without an OS sandbox, but does not prevent a process from writing outside the checkout (such as the run directory, the shared `.git` object store or other host paths).
- **Credential isolation (`enforcement.isolate_credentials: true`):** Opt-in (default off). Removes configured push-credential environment variables (default `SSH_AUTH_SOCK`, `SSH_ASKPASS`, `GIT_ASKPASS`, `GH_TOKEN`, `GITHUB_TOKEN`) and disables git credential helpers via `GIT_CONFIG_*` environment variables for `exec` and `agent` nodes below `lane-push`. Runner adapters that do not advertise `withholds_credentials` fail isolated nodes rather than running them with credentials. Because this only modifies the process environment, it stops accidental pushes rather than a determined session: without an OS sandbox, a process can unset `GIT_CONFIG_*`, re-enable a credential helper, or read credentials stored on disk or in keyrings (`~/.git-credentials`, unencrypted SSH keys, stored `gh` tokens). Server-side branch protection remains the guarantee for protected branches.
- **Prompt isolation and command quoting:** Prompts are read from the workflow directory by default (not the lane worktree, unless `prompt_source: lane` is set), so an agent cannot modify prompts for later nodes. Template placeholders in `exec` commands are shell-quoted automatically.

If you run `dopflow` on untrusted repositories or tasks, run it inside an OS sandbox, container or VM, enable `isolate_credentials` and `disposable-checkout`, and enforce branch protection on the remote.

## Reporting a vulnerability

Report security vulnerabilities privately through **GitHub's private vulnerability reporting** on this repository (`Security` -> `Advisories` -> `Report a vulnerability`).

**Do not** open a public issue, pull request or discussion for a security vulnerability.

Include as much of the following as you can:

- The affected version or commit SHA
- Steps to reproduce or a minimal proof of concept
- The impact and any affected configurations (workflow, policy, adapter)
- Any suggested fix or mitigation

We will acknowledge your report and coordinate a fix and disclosure before making details public.
